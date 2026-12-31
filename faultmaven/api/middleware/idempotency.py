"""Idempotency Middleware

Answers a keyed POST (``Idempotency-Key``) carrying an ``Authorization``
header, valid or not, on every route not declared ``never_replayed``, from a
Redis entry its 2xx answer wrote (one hour TTL). A retry with the same body
gets that answer back, marked ``X-Idempotency-Replayed: true``; one with a
different body is 409 ``IDEMPOTENCY_KEY_REUSE``.

**Claim, then look up, then answer (#2655).** A miss alone proves nothing: a
duplicate overlapping the first request would miss too and run again (a keyed
``POST /cases`` created two cases). So a miss takes an owner-tokened claim
(``idem-inflight:``, a lease renewed while the route runs), looks the entry up
again while holding it, and only then runs the route. The holder writes entry
and case index in one MULTI/EXEC, then releases. A duplicate that finds the
claim held waits for the holder's answer, up to ``IDEMPOTENCY_WAIT_SECONDS``:
the entry appears → replay (or the key-reuse 409); the claim is released with
no entry (a non-2xx, never cached) → it takes the claim, looks up again, and
runs; past the bound, on a Redis error while waiting, or on a failed lookup
under any claim → 409 ``IDEMPOTENCY_REQUEST_IN_PROGRESS`` with
``Retry-After``, a moment, since a retry waits again. A waiter never runs
unclaimed. No claim store (it failed on the first attempt) runs unclaimed, as
before, reported once, whether or not the lookup then reads.

The claim is released on every answer and on an exception, and on a
cancellation before the route runs, best effort: a cancel of the anyio scope
(a shutdown) can cut that release short, and the claim then lapses at its TTL,
a delay of at most the lease, never a second run. It is never released on a
cancellation after the route starts: a cancelled holder may have committed,
so its claim lapses at the TTL instead. The route thus runs once per 2xx
answer, except: a cache write that failed (swallowed, so the answer still goes
out), a holder that died between its commit and the cache write, and a route
that commits then answers 5xx. In each the next holder runs again.
"""

import asyncio
import hashlib
import json
import logging
import time
from typing import Any, Dict, Optional

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from faultmaven.config.idempotency_key import (
    IDEMPOTENCY_CLAIM_PREFIX,
    IDEMPOTENCY_ENTRY_PREFIX,
    IDEMPOTENCY_KEY_REUSE,
    IDEMPOTENCY_REPLAYED_HEADER,
    IDEMPOTENCY_REQUEST_IN_PROGRESS,
    is_valid_idempotency_key,
)
from faultmaven.infrastructure.concurrency.owned_claim import (
    ClaimHeld,
    OwnedClaim,
    renew_every,
    take_claim,
)
from faultmaven.infrastructure.logging.coordinator import current_correlation_id
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.loggable_key import loggable_id

from .route_policy import (
    APP_STATE_POLICY_ATTR as APP_STATE_POLICY_ATTR_INTERNAL,
)
from .route_policy import (
    LEGACY_IDEMPOTENCY_ATTR,
    _read_legacy_exclusions,
    declare_credential_mint,
    policy_for,
)
from .route_policy import (
    normalize_path as _normalize_path,
)

logger = logging.getLogger(__name__)

# Path fragments that must never participate in idempotency replay. Replaying a
# token mint is not idempotency: it serves one caller's credential to whoever
# presents the key next. Excluded structurally rather than relying on the cache
# key being scoped correctly. Erring broad is deliberate.
EXCLUDED_PATH_MARKERS = ("/auth/",)

# Exact paths excluded from idempotency. Kept separate from the substring
# markers above because the obvious substring is unusable here: ``POST
# /api/v1/sessions`` mints a session id already bound to a user_id
# (``modules/auth/api/session.py``). That makes the mint response a credential:
# replaying it serves one caller's identity to whoever presents the key next.
#
# WHAT A SESSION ID IS STILL WORTH, as of contract 6.0.0. The routing half of
# this is now closed: no route derives a ``user_id`` from a session id any
# more. ``create_case_for_session`` did — it read ``session.user_id`` whenever
# no ``Authorization`` header was present — and the route is gone, along with
# the ``user_id`` query parameter that let a caller choose whose identity the
# mint bound in the first place, and ``AuthSessionService.get_user_from_session``,
# whose whole purpose was to answer this question.
#
# The OBSERVABILITY half is closed too, as of fm#1461:
# ``api/middleware/logging.py`` still reads the client-supplied ``X-Session-ID``
# header on every route, but records it as ``claimed_session_id`` and resolves
# it to nobody — ``_get_user_id_from_session`` is gone and ``_bound_attribution``
# has no fallback, so an unauthenticated line reads ``[user: anonymous]``
# instead of naming whoever owned the id the caller sent.
#
# The invariant both halves were measured against — "nothing derives identity
# from a session id alone, not for authorization and not for attribution" — now
# holds, and ``tests/unit/test_actor_is_never_caller_supplied.py`` scans the
# whole package for it rather than watching any one call site.
#
# **This entry still stays**, because it never rested on that invariant alone.
# ``POST /api/v1/sessions`` mints a session id already bound to a ``user_id``,
# and replaying a mint response serves one caller that binding — which is a
# leak whatever else does or does not read it, and is the reason written at the
# top of this comment. What the invariant bounds is the BLAST RADIUS of a
# replay, and the log record is no longer part of it.
#
# A ``/sessions`` substring marker is still not an option: it catches five POST
# routes in this app, among them ``/api/v1/cases/sessions/{session_id}/resume/
# {case_id}``, silently disabling idempotency on routes that need it. Match the
# minting route and nothing else.
EXCLUDED_EXACT_PATHS = frozenset({"/api/v1/sessions"})

# Exclusions this repository cannot write down live in ``route_policy``: the
# served route table is larger than this package, and the same gap exists in
# ``DeduplicationMiddleware`` (fm#1303), so the composition root makes ONE
# declaration that both middlewares read. ``exclude_from_idempotency`` below is
# the spelling fm#1299 shipped and is kept working; new call sites should say
# ``declare_credential_mint``, which records *why* the route is withheld.
#
# A route-level marker (``@router.post(..., idempotent=False)``) would read
# better and cannot drift, but is not reachable for the replay *read*:
# ``BaseHTTPMiddleware.dispatch`` runs before routing, so ``request.scope``
# carries no matched route at the point the exclusion is decided.
APP_STATE_EXCLUSIONS_ATTR = LEGACY_IDEMPOTENCY_ATTR


def exclude_from_idempotency(app, *paths: str) -> frozenset:
    """Declare routes that must never participate in idempotency replay.

    Retained under its fm#1299 name because that is what shipped. It delegates
    to ``declare_credential_mint``, so a caller also gets the deduplication
    exemption that must accompany it — deduplication sits further out and would
    otherwise answer the retry with a 409, blocking through a different door the
    very re-run this exclusion exists to allow (fm#1303).

    Returns the paths withheld from replay — every one, including any the
    fm#1299 ``app.state`` attribute contributes, and *only* those: a path some
    other unit declared ``never_collapsed``-only is not excluded from replay and
    must not be reported as if it were. Call ``declare_credential_mint`` for the
    full policy map.
    """
    declare_credential_mint(app, *paths)
    policy = dict(getattr(app.state, APP_STATE_POLICY_ATTR_INTERNAL, {}) or {})
    excluded = {path for path, entry in policy.items() if entry.never_replayed}
    excluded |= _read_legacy_exclusions(
        getattr(app.state, LEGACY_IDEMPOTENCY_ATTR, None)
    )
    return frozenset(excluded)


# Upper bound on a request body we are willing to buffer for fingerprinting.
# Anything larger is left unbuffered (and unfingerprinted) rather than held in
# memory on every request.
MAX_FINGERPRINTED_BODY_BYTES = 256 * 1024

# Sentinel used in the cache key when the body was deliberately not buffered.
# Not a hex digest, so it can never collide with a real fingerprint.
UNFINGERPRINTED_BODY = "body-unfingerprinted"

#: How many entries one ``UNLINK`` of the case delete names.
ERASE_BATCH = 500

#: The claim's lease, as the KB requests' (``request_idempotency``): renewed
#: every third of it while the route runs, and lapsing within it after the
#: holder dies or is cancelled.
CLAIM_TTL_SECONDS = 60

#: How long a duplicate waits for the holder's answer before the 409. Shorter
#: than the lease, so a dead holder's claim answers the waiter rather than
#: holding it; long enough to cover a case create that the Copilot's retries
#: (after 1 s, then 2 s) overlap, so those retries get the create's answer.
IDEMPOTENCY_WAIT_SECONDS = 10

#: The pause between two looks while waiting: a replay follows the holder's
#: answer within it. Each look is one ``MGET`` of the entry and the claim, so a
#: waiter costs four Redis reads a second, and it tries the claim only once the
#: claim is gone. A waiter whose client disconnects keeps polling until it is
#: answered, at most the wait.
IDEMPOTENCY_POLL_SECONDS = 0.25

#: The divisor of the wait that gives the in-progress 409's ``Retry-After``.
#: A retry under the key waits for the first's answer again, so the pause
#: before it can be short: a fifth of the wait, 2 s ("wait a moment").
RETRY_AFTER_FRACTION_OF_WAIT = 5

#: The detail of the in-progress 409 (ruled copy).
IN_PROGRESS_DETAIL = (
    "This request is still being processed. Wait a moment, then reload: it "
    "may already have gone through."
)

#: The ``request.state`` attribute naming the case a keyed request acts on.
_REPLAY_CASE = "idempotency_replay_case_id"


def case_index_key(key_prefix: str, case_id: str) -> str:
    """The sorted set of replay entries whose request acted on ``case_id``,
    each scored by its expiry (#2624). An entry key never takes this shape: a
    key has at least 8 characters."""
    return f"{key_prefix}case:{case_id}"


def declare_replay_case(request: Request, case_id: str) -> None:
    """Name the case this request acts on, so its cached answer is indexed by
    that case and erased by its delete (#2624). Set by the route or a
    dependency; the middleware reads it after the route answers."""
    setattr(request.state, _REPLAY_CASE, case_id)


async def declare_replay_case_from_path(request: Request) -> None:
    """A router dependency: the case a route's ``{case_id}`` path names."""
    if case_id := request.path_params.get("case_id"):
        declare_replay_case(request, case_id)


async def declare_replay_case_from_query(request: Request) -> None:
    """A route dependency: the case a route's ``case_id`` query names."""
    if case_id := request.query_params.get("case_id"):
        declare_replay_case(request, case_id)


class IdempotencyMiddleware(BaseHTTPMiddleware):
    """Middleware to handle idempotency keys for POST operations."""

    def __init__(self, app: ASGIApp, redis_client=None):
        super().__init__(app)
        self.redis_client = redis_client
        self.ttl_seconds = 3600  # 1 hour TTL for idempotency keys
        self.key_prefix = IDEMPOTENCY_ENTRY_PREFIX
        # (policy object, derived replay-exclusion set). policy_for returns a
        # stable object per declaration, so this is an identity check on the hot
        # path rather than a rebuild of the set on every POST.
        self._replay_exclusions = None
        self._resolved = redis_client is not None
        # What the constructor was handed, restored on ``shutdown``.
        self._injected_redis = redis_client
        # Whether ``redis_client`` is one the factory built for this middleware
        # alone, and so its to close. Recorded where it is resolved.
        self._owns_redis = False
        # The event loop that owned client was resolved on: a redis-py asyncio
        # pool is bound to it, and only that loop can close it.
        self._redis_loop: Optional[asyncio.AbstractEventLoop] = None

    def _ensure_redis(self, request: Request) -> None:
        """Resolve the Redis client lazily on first use.

        Starlette middleware is constructed at import time, before the lifespan
        startup that creates the Redis client — so a client passed in __init__ is
        None at that point. ``resolve_redis_client`` performs the shared lazy
        resolution (injected → app.state → central factory) and always returns a
        working client.
        """
        if self._resolved:
            return
        from ...infrastructure.redis_client import is_fakeredis, resolve_redis_client

        shared = getattr(request.app.state, "redis_client", None)
        self.redis_client = resolve_redis_client(request, injected=self.redis_client)
        # Neither injected nor the app's shared client: the factory built it for
        # this middleware, unless it handed back the loop's shared FakeRedis.
        self._owns_redis = (
            self.redis_client is not None
            and self.redis_client is not self._injected_redis
            and self.redis_client is not shared
            and not is_fakeredis(self.redis_client)
        )
        try:
            # Resolved from ``dispatch``, so a loop is running; a direct call
            # outside one has no loop to bind and records none.
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        self._redis_loop = running if self._owns_redis else None
        self._resolved = True

    async def shutdown(self) -> None:
        """End this middleware's service: close the client only if it built it.

        Called by ``shutdown_protection`` when the app stops serving. The shared
        client belongs to the composition root and an injected one to whoever
        injected it; a client the factory built for this middleware alone is
        closed here. The next request resolves afresh. Idempotent.

        A client it built on another event loop is let go of with a warning
        rather than closed: only that loop can close it, and a shutdown must not
        raise.
        """
        client, owned, client_loop = (
            self.redis_client,
            self._owns_redis,
            self._redis_loop,
        )
        self.redis_client = self._injected_redis
        self._resolved = self._injected_redis is not None
        self._owns_redis = False
        self._redis_loop = None
        if client is None or not owned:
            return
        if client_loop is not None and client_loop is not asyncio.get_running_loop():
            logger.warning(
                "Idempotency's own Redis client was opened on another event "
                "loop, which is the only one that can close it; letting go of it "
                "unclosed"
            )
            return
        try:
            await client.aclose()
        except Exception as e:
            logger.debug(
                f"Closing the idempotency Redis client failed: {exception_log_name(e)}"
            )

    @property
    def owned_client_loop(self) -> Optional[asyncio.AbstractEventLoop]:
        """The loop of a Redis client this middleware built itself, or ``None``."""
        return self._redis_loop if self._owns_redis else None

    async def dispatch(self, request: Request, call_next):
        """Process request with idempotency checking."""

        # Only handle POST requests
        if request.method != "POST":
            return await call_next(request)

        # Authentication endpoints never participate: a replayed token mint
        # hands the first caller's credential to the next one. The same applies
        # to any minting route a composed deployment declares — the rule is
        # about what the response body is, not about which repository serves it.
        if self._is_excluded_path(
            request.url.path, self._declared_exclusions(request)
        ) or self._is_templated_exclusion(request):
            return await call_next(request)

        # Check for idempotency key
        idempotency_key = request.headers.get("Idempotency-Key")
        if not idempotency_key:
            return await call_next(request)

        # Validate idempotency key format (UUID-like)
        if not self._is_valid_idempotency_key(idempotency_key):
            return JSONResponse(
                status_code=400,
                content={
                    "detail": "Invalid Idempotency-Key format. Must be a valid UUID or similar identifier.",
                    "error_type": "InvalidIdempotencyKey",
                    "correlation_id": current_correlation_id(),
                    "timestamp": self._get_timestamp(),
                },
            )

        # Scope the cache to the principal behind the request. A request that
        # carries no credential must not participate in idempotency in either
        # direction — it may neither read nor write the cache. Unidentified
        # callers would otherwise all share one bucket, and because the cache
        # lookup happens before ``call_next`` (route-level ``Depends`` auth
        # never runs on a hit) an unauthenticated request could be served an
        # authenticated caller's response body.
        caller_identity = await self._caller_identity(request)
        if caller_identity is None:
            return await call_next(request)

        # Whether the downstream stack has already been invoked. The recovery
        # path below may only retry work that never reached the route: once
        # ``call_next`` has been entered the route may have run (or partially
        # run), and calling it again would execute the handler a second time
        # for a single client request.
        downstream_invoked = False

        try:
            # Resolve the Redis client lazily (after startup has populated
            # app.state). Kept inside the try so any failure during resolution
            # degrades gracefully (process the request) rather than 500-ing.
            self._ensure_redis(request)
            if self.redis_client is None:
                downstream_invoked = True
                return await call_next(request)

            # Create cache key
            body_fingerprint = await self._body_fingerprint(request)
            cache_key = self._create_cache_key(
                idempotency_key, request, caller_identity
            )

            # The fast path: a hit is answered without a claim. A miss is
            # repeated under the claim before anything runs (#2655).
            cached_response = await self._get_cached_response(cache_key)
            if cached_response:
                return self._answer_cached(
                    cached_response, body_fingerprint, idempotency_key
                )

            claim, answer = await self._claim_or_answer(
                cache_key, body_fingerprint, idempotency_key
            )
            if answer is not None:
                return answer

            # Process request normally. The state is created in the scope
            # first, so the case a route declares lands where this reads it.
            state = request.state
            downstream_invoked = True
            try:
                response = await call_next(request)

                # Cache successful responses (2xx status codes), then release.
                if 200 <= response.status_code < 300:
                    await self._cache_response(
                        cache_key,
                        response,
                        idempotency_key,
                        body_fingerprint,
                        getattr(state, _REPLAY_CASE, None),
                    )
            except Exception:
                await self._release(claim)
                raise
            # A cancellation (not an ``Exception``) keeps the claim: the route
            # may have committed, so the claim lapses at its TTL instead.
            await self._release(claim)
            return response

        except Exception as e:
            if downstream_invoked:
                # The route already ran, or failed on its way to running.
                # Retrying here would execute a non-idempotent handler twice
                # for one client request — exactly what this middleware exists
                # to prevent. Let the error surface to the error handlers.
                raise
            logger.error(f"Error in idempotency middleware: {exception_log_name(e)}")
            # The failure happened before the request reached the route, so
            # degrading to a normal, uncached request is safe.
            return await call_next(request)

    async def _claim_or_answer(
        self, cache_key: str, body_fingerprint: str, idempotency_key: str
    ) -> "tuple[Optional[OwnedClaim], Optional[Response]]":
        """Claim the key and look its entry up again, or answer (#2655).

        ``(claim, None)`` runs the route holding ``claim``, ``None`` when the
        claim store failed on the first attempt. ``(None, answer)`` answers
        without running: a replay or the key-reuse 409 from an entry found, or
        the in-progress 409 once the wait is spent, or when Redis fails a
        lookup under the claim or a waiter's read or claim.
        """
        name = IDEMPOTENCY_CLAIM_PREFIX + cache_key[len(self.key_prefix) :]
        loop = asyncio.get_running_loop()
        deadline: Optional[float] = None
        while True:
            held = False
            try:
                claim = await take_claim(
                    self.redis_client,
                    name,
                    ttl_seconds=CLAIM_TTL_SECONDS,
                    purpose=(
                        "keyed requests the idempotency middleware answers (a "
                        "duplicate already waiting on one is refused instead)"
                    ),
                    backstop="a retry after the first answers still replays it",
                    renew=renew_every(CLAIM_TTL_SECONDS / 3),
                )
            except ClaimHeld:
                held = True
            if not held:
                if claim is None and deadline is not None:
                    # The store failed while this request waited: never unclaimed.
                    return None, self._in_progress()
                return await self._look_up_holding(
                    claim, cache_key, body_fingerprint, idempotency_key
                )

            if deadline is None:
                deadline = loop.time() + IDEMPOTENCY_WAIT_SECONDS
            while True:
                await asyncio.sleep(IDEMPOTENCY_POLL_SECONDS)
                try:
                    raw, holder = await self.redis_client.mget(cache_key, name)
                    entry = json.loads(raw) if raw else None
                except Exception as e:
                    logger.warning(
                        f"Idempotency wait could not read: {exception_log_name(e)}"
                    )
                    return None, self._in_progress()
                if entry:
                    return None, self._answer_cached(
                        entry, body_fingerprint, idempotency_key
                    )
                if holder is None:
                    break  # released with no entry: try to take it
                if loop.time() >= deadline:
                    return None, self._in_progress()

    async def _look_up_holding(
        self,
        claim: Optional[OwnedClaim],
        cache_key: str,
        body_fingerprint: str,
        idempotency_key: str,
    ) -> "tuple[Optional[OwnedClaim], Optional[Response]]":
        """The lookup under the claim. Nothing has run yet, so the claim goes
        on any exit but running the route, a cancellation included (best
        effort). Under a held claim a failed read is the in-progress 409, never
        a run: a request that won a claim just released may be the duplicate
        of one that answered. With no claim (the store failed on the first
        attempt) it runs unclaimed, as the fast path's failed read would."""
        try:
            raw = await self.redis_client.get(cache_key)
            entry = json.loads(raw) if raw else None
        except Exception as e:
            logger.warning(
                f"Idempotency lookup under the claim could not read: "
                f"{exception_log_name(e)}"
            )
            if claim is None:
                return None, None
            await self._release(claim)
            return None, self._in_progress()
        except BaseException:
            await self._release(claim)
            raise
        if entry:
            await self._release(claim)
            return None, self._answer_cached(entry, body_fingerprint, idempotency_key)
        return claim, None

    @staticmethod
    async def _release(claim: Optional[OwnedClaim]) -> None:
        if claim is not None:
            await claim.release()

    def _in_progress(self) -> JSONResponse:
        """The 409 for a duplicate whose first request has not answered within
        the wait, or whose wait Redis failed. ``Retry-After`` is a moment
        (``RETRY_AFTER_FRACTION_OF_WAIT``): a retry waits again."""
        retry_after = max(1, IDEMPOTENCY_WAIT_SECONDS // RETRY_AFTER_FRACTION_OF_WAIT)
        return JSONResponse(
            status_code=409,
            headers={
                "x-error-code": IDEMPOTENCY_REQUEST_IN_PROGRESS,
                "Retry-After": str(retry_after),
            },
            content={
                "detail": IN_PROGRESS_DETAIL,
                "error_type": "IdempotencyRequestInProgress",
                "error_code": IDEMPOTENCY_REQUEST_IN_PROGRESS,
                "correlation_id": current_correlation_id(),
                "timestamp": self._get_timestamp(),
            },
        )

    def _answer_cached(
        self,
        cached_response: Dict[str, Any],
        body_fingerprint: str,
        idempotency_key: str,
    ) -> Response:
        """Replay a cached answer, or refuse a different body under its key."""
        # The body is compared here rather than folded into the key.
        # Keying on it would make a reused key with a different body a
        # cache *miss*, which silently executes a second time and
        # creates a second resource. Replay only when the stored and
        # incoming bodies are shown to be the same:
        #
        #   both fingerprinted and equal -> replay
        #   both unfingerprinted         -> replay (equal sentinels)
        #   different, or only one       -> 409, do not execute
        #
        # The both-unfingerprinted case is what a keyed multipart or
        # oversized request gets: its body is never buffered, so the
        # key alone identifies it. Turn submission, the copilot's hot
        # retry path, no longer reaches here at all: its replay is the
        # turn receipt committed with the turn (#1888), which does
        # fingerprint the turn's inputs, and the route is declared
        # ``never_replayed`` so this cache cannot answer it differently.
        if cached_response.get("body_fingerprint") != body_fingerprint:
            logger.warning(
                f"Idempotency key reused with a different request body: "
                f"{loggable_id(idempotency_key)}"
            )
            return JSONResponse(
                status_code=409,
                # Labelled, and that is load-bearing rather than
                # decorative. Several unrelated conflicts share 409, and
                # a client cannot tell them apart from the body: the
                # Slack agent reads an **unlabelled** 409 on the turn
                # POST as "this case is terminal" and tells the user
                # their investigation is closed. Key reuse is not
                # terminal and not even about the case, so going out
                # unlabelled would make it a false claim about the
                # user's investigation. A label the client does not
                # recognize falls through to its generic 4xx handling,
                # which is the honest answer for a conflict it does not
                # model — so labelling can only narrow the damage.
                headers={"x-error-code": IDEMPOTENCY_KEY_REUSE},
                content={
                    "detail": (
                        "This Idempotency-Key was already used with a "
                        "different request body. Use a new key for a "
                        "different request, or retry the original "
                        "request unchanged."
                    ),
                    "error_type": "IdempotencyKeyReuse",
                    "error_code": IDEMPOTENCY_KEY_REUSE,
                    "correlation_id": current_correlation_id(),
                    "timestamp": self._get_timestamp(),
                },
            )

        logger.info(
            f"Returning cached response for idempotency key: {loggable_id(idempotency_key)}"
        )
        return self._create_response_from_cache(cached_response)

    def _is_valid_idempotency_key(self, key: str) -> bool:
        """Validate idempotency key format: the one grammar every layer reads
        (``faultmaven.config.idempotency_key``)."""
        return is_valid_idempotency_key(key)

    def _declared_exclusions(self, request: Request) -> frozenset:
        """Paths the composition root withheld from replay, for this app.

        Delegated to ``route_policy`` so this middleware and
        ``DeduplicationMiddleware`` can never disagree about what was declared,
        and so the defensive reading of a hand-assigned ``app.state`` value —
        and the once-per-process reporting of a malformed one — lives in one
        place rather than being implemented twice with two sets of edge cases.
        """
        policy = policy_for(request)
        cached = self._replay_exclusions
        if cached is not None and cached[0] is policy:
            return cached[1]
        excluded = frozenset(
            path for path, entry in policy.items() if entry.never_replayed
        )
        self._replay_exclusions = (policy, excluded)
        return excluded

    def _is_templated_exclusion(self, request: Request) -> bool:
        """Whether a route TEMPLATE the composition root declared withholds
        this request from replay (``route_policy``'s templated tier, #1888).

        Separate from ``_is_excluded_path`` because a template is matched by
        the regex Starlette compiles for it, which only the policy map holds;
        the exact tiers stay string comparisons.
        """
        return policy_for(request).templated(request.url.path).never_replayed

    def _is_excluded_path(self, path: str, declared: frozenset = frozenset()) -> bool:
        """Whether this path is structurally excluded from idempotency.

        The trailing slash is normalised away first: this middleware is
        installed *outside* ``TrailingSlashMiddleware``, so it sees the path as
        the client sent it. Without normalising, ``POST /api/v1/sessions/``
        would slip past an exact-path exclusion that ``POST /api/v1/sessions``
        is caught by.

        ``declared`` carries the composition root's own exclusions (already
        normalised). They are checked as exact paths, never as substring
        markers: the marker tier stays owned by this file, where the reasoning
        for why ``/sessions`` is unusable as one is written down and can be
        weighed against the real route table.

        The markers are matched against the **raw** path on purpose, and that
        asymmetry with the two exact tiers is load-bearing rather than an
        oversight. Normalising first strips the trailing slash, and ``/auth/``
        appears in ``POST /api/v1/auth/`` only *before* that strip — so routing
        the marker through ``normalized`` would stop excluding a credential mint
        this middleware excludes today. Exact comparison needs the normalisation
        (``/api/v1/sessions/`` must equal ``/api/v1/sessions``); substring
        containment is only ever widened by keeping the raw form.
        """
        normalized = _normalize_path(path)
        if normalized in EXCLUDED_EXACT_PATHS or normalized in declared:
            return True
        return any(marker in path for marker in EXCLUDED_PATH_MARKERS)

    def _auth_service(self, request: Request):
        """The verifier used to name the principal, or ``None``.

        Read straight off ``app.state`` — wired by the composition root in
        ``main.py`` beside the other auth services — rather than through
        ``api.middleware.auth.get_auth_service``, which refuses with a 503 when
        none is wired (#2103). An app without the service wired simply falls
        back to the raw-credential scope below, which is what this middleware
        did for every request before fm#1087.
        """
        try:
            return getattr(request.app.state, "auth_service", None)
        except Exception:  # pragma: no cover - defensive
            return None

    async def _caller_identity(self, request: Request) -> Optional[str]:
        """Name the principal this request belongs to, as a cache scope.

        ``Authorization`` is **required**: it is the only header a caller cannot
        simply choose. ``X-Session-ID`` is client-supplied and guessable, so
        accepting it alone would let one caller pre-seed a bucket that a later
        caller with the same session id is then served from.

        Returns ``None`` when there is no ``Authorization`` header, which the
        dispatcher treats as "do not participate in idempotency" — the same
        fail-closed shape as ``DeduplicationMiddleware`` returning a ``None``
        request hash when there is no session id.

        **Scope the bucket to the principal, not to the credential (fm#1087).**
        Hashing the raw ``Authorization`` header put every rotation of a
        caller's credential in a different bucket. The copilot refreshes its
        access token periodically, so a retry issued after a refresh carried a
        new bearer string, missed the cache and executed the turn a second time
        — committing a duplicate message to the case. That is the identical
        failure this middleware already reasons about for ``X-Session-ID``,
        which is excluded *because* it rotates; the access token rotates the
        same way, on the same 401 -> refresh -> retry path, and the exclusion
        had only ever been applied to one of the two rotating identifiers.

        One authenticated principal replaying its own response across two
        access tokens is correct behaviour, not a leak — exactly as it is
        across two session ids.

        **Why ``sub`` is safe here and was not before.** The previous docstring
        refused to key on a JWT claim, and its reasoning was right for the code
        as written: this middleware runs before route-level ``Depends`` auth, so
        an *undecoded* claim is attacker-controlled, and because a cache hit
        returns before ``call_next`` a forged token would have been a
        bucket-selection primitive over other callers' response bodies. That is
        a statement about ordering, not an immutable constraint. The token is
        now verified **here**, by the same
        ``AuthService.verify_token_with_revocation_check`` the mandatory-auth
        middleware, the tenant binder and the optional-auth dependency use:
        signature, expiry, issuer, audience, required claims, ``type ==
        "access"`` and the revocation list. A ``sub`` that survives that is not
        forgeable without already holding a live credential for that principal.
        The scope is that ``sub`` *and* the verified ``enterprise_id``
        alongside it — see ``_verified_principal`` for why the enterprise is
        carried rather than assumed.

        The revocation half is not best-effort any more (#1478):
        ``AuthService._is_revoked`` now REFUSES when the store cannot be read,
        rather than reporting "not revoked". For this middleware that failure
        arrives like any other — it is caught below, the principal cannot be
        named, and the scope narrows to the raw credential hash — and the
        request then reaches the route's own auth dependency, which answers
        503. So a store outage no longer lets a revoked token scope as a
        principal here; it simply stops naming principals at all, which is the
        narrowest scope available and can only cost a replay.

        Verification failure is **not** an error path: an unverifiable
        ``Authorization`` header names no principal, so the identity falls back
        to the raw credential hash — the narrowest scope available, reachable
        only by a caller presenting that byte-identical header. Narrowing can
        cost a replay; it can never serve one caller another's body. This is
        also the path an app takes when no ``AuthService`` is wired, and it is
        what keeps a non-JWT bearer scheme scoped rather than silently
        unprotected.

        The two scopes are namespaced apart so a verified principal and a raw
        credential can never hash into the same bucket. Both are hashed, so no
        credential material and no user id reaches Redis keys or logs.

        The namespacing does mean one *new* fork, and it is deliberate: a token
        that verified on the first attempt and has since expired or been revoked
        moves from the ``sub`` scope to the ``raw`` one, so that retry misses
        where the old code would have replayed. On every surface this feature
        exists for — turn submission, case creation, closure, reports — the miss
        cannot duplicate anything: they take ``require_authentication``, which
        rejects that same dead token, so the request falls through to the 401 it
        was going to get anyway, and a 401 is never cached.

        The exhaustive residual, stated rather than waved at: three POST routes
        admit an unverified caller via ``get_current_user_optional``. Two are
        searches (``/knowledge/search``, ``/knowledge/documents/search``), which
        re-run harmlessly. The third, ``/cases/sessions/{sid}/case``, falls back
        to the session's user — and only its ``force_new=true`` variant creates
        anything, since ``force_new=false`` returns the session's existing case
        by construction. A dead-credential retry there re-runs where it used to
        replay. ``POST /api/v1/sessions`` is already excluded structurally.

        The copilot reaches none of that: on a 401 it refreshes and retries with
        a *new* token, which is the case this change exists to fix.
        """
        authorization = request.headers.get("Authorization")
        if not authorization:
            return None

        principal = await self._verified_principal(request, authorization)
        if principal is not None:
            return f"sub:{hashlib.sha256(principal.encode('utf-8')).hexdigest()}"

        return f"raw:{hashlib.sha256(authorization.encode('utf-8')).hexdigest()}"

    async def _verified_principal(
        self, request: Request, authorization: str
    ) -> Optional[str]:
        """The verified principal as scope material, or ``None``.

        The material is the ``sub`` **and** the ``enterprise_id`` the token
        was minted under, both read from the same verified claim set.

        The ENTERPRISE is the term here, not the organization, because this
        partitions cached response BODIES and the enterprise is what isolates
        (ADR-017 D1). The organization answers who pays and is absent from most
        tokens, so keying on it would put every organization-less account in one
        bucket and would partition on a value that grants nothing.

        Carrying the enterprise is not defence in depth for its own sake; it
        replaces a cross-module invariant with structure. Hashing the raw
        ``Authorization`` header distinguished tenants as a side effect, because
        the claim is inside the signed token. Keying on ``sub`` alone would drop
        that, and the safety of dropping it would rest on
        ``resolve_enterprise_claim`` reading the tenant off the user record — so
        that two tokens for one ``sub`` always agree on it. That holds today
        (``users.enterprise_id`` is NOT NULL and is the account's one anchor),
        but it holds in ``jwt_token_generator``, not here: a break-glass rebind,
        a retirement that moves an account, or any future path where the tenant
        rides the credential rather than the row, would put two different-tenant
        requests in one bucket. A cache hit
        returns before ``call_next``, so the second would be served the first's
        body — the failure class the original docstring was written to prevent,
        reached from the other side. Multi-tenancy is on the beta path, so this
        is a matter of when it is exercised.

        Folding it in cannot backfire, because an extra term can only **split**
        buckets, never merge them: two principals with different ``sub`` never
        collide whatever their org says. A missing, stale or wrong org can
        therefore cost a replay; it can never serve one caller another's body.

        Every failure — no bearer token, no verifier wired, bad signature,
        expired, revoked, wrong token type, or a claim set that does not carry a
        usable ``sub`` — returns ``None`` so the caller falls back to the
        raw-credential scope. Nothing here may raise: this runs before
        ``dispatch``'s try block, and idempotency scoping must never turn a
        serviceable request into a 500.

        Everything is therefore inside the guard, including two things that look
        like they do not need to be. The lazy import resolves at request time,
        so it can fail at request time — a circular import through a partially
        initialized module, or ``_extract_token`` being renamed in ``auth.py``,
        which neither startup nor ``lint-imports`` would catch. And the claim
        reads are safe only because ``verify_token_with_revocation_check`` is
        typed ``-> Dict[str, Any]`` and raises on every failure path, so
        ``claims`` is never ``None`` — a type contract in another module, which
        is not what "must never 500" should rest on. Both would land as a 500 on
        every POST carrying an ``Idempotency-Key``; inside the guard they
        degrade to the raw scope like any other reason the principal cannot be
        named.
        """
        try:
            from .auth import _extract_token

            token = _extract_token(authorization, None)
            if not token:
                return None

            auth_service = self._auth_service(request)
            if auth_service is None:
                return None

            claims = await auth_service.verify_token_with_revocation_check(
                token, token_type="access"
            )

            subject = claims.get("sub")
            if not isinstance(subject, str) or not subject:
                return None

            enterprise = claims.get("enterprise_id")
            if not isinstance(enterprise, str):
                enterprise = ""

            # A separator no id can contain, so ``(sub, enterprise)`` pairs
            # cannot be re-partitioned into the same string by a value that
            # happens to span the boundary.
            return f"{subject}\x1f{enterprise}"
        except Exception as e:
            logger.debug(
                f"Idempotency scope falling back to raw credential: {exception_log_name(e)}"
            )
            return None

    async def _body_fingerprint(self, request: Request) -> str:
        """Fingerprint the request body so a reused key cannot swap payloads.

        Buffering a body inside ``BaseHTTPMiddleware`` is safe here because
        Starlette wraps the request in ``_CachedRequest``: once ``body()`` has
        been awaited, ``wrapped_receive`` replays the cached bytes to the
        downstream app rather than starving it. That replay is the whole of the
        guarantee, and it is pinned by tests that assert a downstream route
        receives the exact bytes (see the body-integrity tests in
        ``tests/unit/api/middleware/test_idempotency_caller_scoping.py``) — not
        by anything this function does.

        The ``wrapped_receive`` probe below is a cheap tripwire, not the
        safety mechanism: ``BaseHTTPMiddleware.__call__`` already reads that
        attribute before dispatch, so in practice it is always present. It is
        kept only so that a future refactor placing this middleware outside
        ``BaseHTTPMiddleware`` degrades to no fingerprint instead of consuming
        a body nothing will replay.

        Buffering is skipped for anything that is not a declared, bounded JSON
        payload; upload paths (multipart, streamed, oversized) are never read.
        """
        if not hasattr(request, "wrapped_receive"):
            return UNFINGERPRINTED_BODY

        content_type = request.headers.get("content-type", "")
        if content_type.split(";")[0].strip().lower() != "application/json":
            return UNFINGERPRINTED_BODY

        content_length = request.headers.get("content-length")
        if content_length is None:
            return UNFINGERPRINTED_BODY
        try:
            declared_length = int(content_length)
        except ValueError:
            return UNFINGERPRINTED_BODY
        if declared_length > MAX_FINGERPRINTED_BODY_BYTES:
            return UNFINGERPRINTED_BODY

        try:
            body = await request.body()
        except Exception as e:  # pragma: no cover - defensive
            logger.debug(
                f"Could not buffer request body for fingerprinting: {exception_log_name(e)}"
            )
            return UNFINGERPRINTED_BODY

        return hashlib.sha256(body).hexdigest()

    def _create_cache_key(
        self,
        idempotency_key: str,
        request: Request,
        caller_identity: str,
    ) -> str:
        """Create a Redis cache key scoped to caller and route.

        The key must not be reachable by anyone but the principal that created
        it, so caller identity is part of the hashed material rather than an
        advisory extra. It identifies the *principal* rather than the
        credential, so a retry that straddles a token refresh still lands in the
        bucket its first attempt wrote (fm#1087) — see ``_caller_identity``.

        The query string is included because it selects behaviour, not just
        presentation: ``POST /api/v1/cases/sessions/{sid}/case?force_new=true``
        and ``?force_new=false`` are different operations, and without the query
        they hash identically for one caller and key — so the second would be
        served the first's response and never run.

        The request body is deliberately **absent** here. It lives in the cached
        payload instead, so that a reused key with a different body is a
        detectable conflict rather than a cache miss that silently executes a
        second time. See ``dispatch``.
        """
        # Normalise the trailing slash, as ``_is_excluded_path`` does and for the
        # same reason: this middleware sits *outside* ``TrailingSlashMiddleware``,
        # so it sees the client's raw path while the route sees the normalised
        # one. ``/api/v1/cases`` and ``/api/v1/cases/`` reach the same handler,
        # so keying them apart would let a retry that varies only by the slash
        # execute twice. Merging them is not a widening — it makes the key agree
        # with the routing that actually happens.
        #
        # The query string keeps its exact value: unlike the trailing slash it
        # is never normalised downstream, and two different queries really are
        # two different operations.
        normalized_path = _normalize_path(request.url.path)
        method_path = f"{request.method}:{normalized_path}"
        combined = "|".join(
            [idempotency_key, method_path, request.url.query, caller_identity]
        )
        hash_suffix = hashlib.sha256(combined.encode()).hexdigest()[:32]
        return f"{self.key_prefix}{idempotency_key}:{hash_suffix}"

    async def _get_cached_response(self, cache_key: str) -> Optional[Dict[str, Any]]:
        """Retrieve cached response from Redis."""
        try:
            cached_data = await self.redis_client.get(cache_key)
            if cached_data:
                return json.loads(cached_data)
        except Exception as e:
            logger.error(f"Error retrieving cached response: {exception_log_name(e)}")
        return None

    async def _cache_response(
        self,
        cache_key: str,
        response: Response,
        idempotency_key: str,
        body_fingerprint: str,
        case_id: Optional[str],
    ):
        """Cache response in Redis with TTL.

        Caching drains ``response.body_iterator``, which is single-use, so the
        drained bytes must be put back on *every* path out of this method. If
        the restore is skipped — a Redis error between the drain and the
        restore used to do exactly that — the client receives the original
        status and Content-Length with a zero-byte body: a silent truncation of
        every idempotent POST response for as long as Redis is unreachable.

        The entry's key also joins the index of the case its route declared
        (``declare_replay_case``), scored by its expiry, so the case delete can
        find it (#2624); the same write drops the index's expired members.
        Entry and index commit in ONE MULTI/EXEC: a pipeline that is not a
        transaction can commit the entry and lose the index on a dropped
        connection.
        """
        body = b""
        try:
            # Read response body
            async for chunk in response.body_iterator:
                body += chunk

            # Prepare cache data
            cache_data = {
                "status_code": response.status_code,
                "headers": dict(response.headers),
                "body": body.decode("utf-8") if body else "",
                "content_type": response.headers.get(
                    "content-type", "application/json"
                ),
                "idempotency_key": idempotency_key,
                # Stored so a later request under the same key can be shown to
                # carry the same body before its response is replayed.
                "body_fingerprint": body_fingerprint,
                "cached_at": self._get_timestamp(),
            }

            transaction = self.redis_client.pipeline(transaction=True)
            transaction.setex(cache_key, self.ttl_seconds, json.dumps(cache_data))
            if case_id:
                index, now = case_index_key(self.key_prefix, case_id), time.time()
                transaction.zadd(index, {cache_key: now + self.ttl_seconds})
                transaction.zremrangebyscore(index, "-inf", now)
                transaction.expire(index, self.ttl_seconds)
            await transaction.execute()

            logger.info(
                f"Cached response for idempotency key: {loggable_id(idempotency_key)}"
            )

        except Exception as e:
            logger.error(f"Error caching response: {exception_log_name(e)}")
        finally:
            # Always hand the drained body back to the client, whether or not
            # it was successfully cached. Caching is best-effort; delivering
            # the response is not.
            response.body_iterator = self._create_body_iterator(body)

    def _create_response_from_cache(self, cached_data: Dict[str, Any]) -> Response:
        """Create FastAPI response from cached data."""
        headers = cached_data.get("headers", {})

        # Add cache indicator header
        headers[IDEMPOTENCY_REPLAYED_HEADER] = "true"

        # Create appropriate response type
        content_type = cached_data.get("content_type", "application/json")
        body = cached_data.get("body", "")

        if content_type.startswith("application/json"):
            try:
                json_body = json.loads(body) if body else {}
                return JSONResponse(
                    status_code=cached_data["status_code"],
                    content=json_body,
                    headers=headers,
                )
            except json.JSONDecodeError:
                pass

        # Fallback to generic response
        return Response(
            status_code=cached_data["status_code"],
            content=body,
            headers=headers,
            media_type=content_type,
        )

    def _create_body_iterator(self, body: bytes):
        """Create async iterator for response body."""

        async def body_iterator():
            yield body

        return body_iterator()

    def _get_timestamp(self) -> str:
        """Get ISO timestamp for caching."""
        from datetime import datetime, timezone

        from faultmaven.utils.serialization import to_json_compatible

        return to_json_compatible(datetime.now(timezone.utc))


class IdempotencyReplayEraser:
    """The case delete's eraser for replayed answers (#2624): every entry whose
    request acted on the case. It reads the index, then unlinks each batch and
    removes it from the index in ONE MULTI/EXEC, never dropping the index whole:
    a failure part-way leaves the rest indexed for the retry, and an entry
    cached after the read stays indexed for a later delete. Returns the entries
    actually removed. A Redis error raises, which keeps the case row for a
    retry (#1016).

    It reads only members scored after now. A stale member's entry expired by
    the index's own record, and its key, which names no case, may since hold
    another case's entry: a later write of it for this case would have
    re-scored the member. That line is approximate. A score is taken before
    its write commits, so it falls short of its entry's expiry by the write's
    commit delay: the eraser skips an entry of the case in that last interval,
    and the entry outlives the delete by at most the delay. Clocks out of step
    between replicas move the line by their skew, either way: a writer clock
    behind the eraser's lengthens that interval by the skew, and one ahead
    lets a case's delete unlink another case's entry whose key was reused
    within the skew of its expiry.

    It reaches the middleware's keys only because both hold the same Redis: in
    production both come from the composition root (``bootstrap/composition.py``
    sets ``app.state.redis_client``, and ``create_case_service`` hands the same
    client to the erasers); on standalone every FakeRedis client shares the one
    in-process server (``infrastructure/redis_client.py``).
    """

    store_name = "idempotency_replays"

    def __init__(self, redis_client: Any, key_prefix: str = IDEMPOTENCY_ENTRY_PREFIX):
        self.redis_client = redis_client
        self.key_prefix = key_prefix

    async def erase_case(self, case_id: str, enterprise_id: str) -> int:
        index = case_index_key(self.key_prefix, case_id)
        entries = await self.redis_client.zrange(
            index, time.time(), "+inf", byscore=True
        )
        removed = 0
        for start in range(0, len(entries), ERASE_BATCH):
            batch = entries[start : start + ERASE_BATCH]
            transaction = self.redis_client.pipeline(transaction=True)
            transaction.unlink(*batch)
            transaction.zrem(index, *batch)
            unlinked, _ = await transaction.execute()
            removed += int(unlinked)
        return removed


def create_idempotency_middleware(
    app: ASGIApp, redis_client=None
) -> IdempotencyMiddleware:
    """Factory function to create idempotency middleware with Redis client."""
    return IdempotencyMiddleware(app, redis_client=redis_client)
