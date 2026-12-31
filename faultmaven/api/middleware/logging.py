"""
Unified logging middleware for FaultMaven API.

This middleware integrates with the new logging infrastructure (Phase 1 & 2)
using LoggingCoordinator for request-scoped coordination and the enhanced
logging configuration for structured output.

It also carries the caller's session id across the lines of one request, for
correlation — and only for correlation.

Every line's ``user_id`` comes from the ``RequestPrincipal`` the tenancy binder
publishes on ``request.state`` (``api/middleware/tenant_scope.py``), which is the
only place per request that verifies the token. Nothing else may name an account
here.

**Who the request was is never derived from what the request said it was**
(fm#1461). A session id is read off the ``X-Session-ID`` header, the
``session_id`` query parameter or a ``session_id`` body field — three channels
the caller fills in — and this middleware used to resolve it through the session
store and stamp the owner into ``user_id`` whenever the principal named nobody.
An unauthenticated request carrying somebody else's session id was therefore
recorded against that somebody, in the durable record an incident review reads.
Nothing was ever *authorized* by it; what was corrupted was the record.

So the two values are now two fields, and the names say which is which:

* ``user_id`` — the verified subject, or ``None``. Never a guess. The prose
  tail says ``[user: anonymous]`` when a binder ran and verified nobody, and
  says nothing at all when no binder ran, because those are different facts.
* ``claimed_session_id`` — the caller's own session id, recorded because it is
  genuinely useful for correlation, under a name no reader can mistake for
  identity. The rule is "fields that name WHO are verified; fields that name
  WHAT need not be". Its text is kept only when it has the shape of an id we
  mint (``loggable_id``, #3621).
* ``claimed_case_id`` — the case the request named, by the same token: a WHAT,
  so it need not be verified, but named for where it came from. Under the
  plain ``case_id`` it was stamped on every record of the request and
  displaced the case a line was actually about, as the code logging it knew
  it (#2268).

The cost is accepted and was ruled on: the single-tenant arm deliberately never
reads the token, so its principal names no user and its lines now say
``anonymous`` where they used to say whoever the session id pointed at. A name
that may be the wrong name is worse than no name.
"""

import json
import time
from typing import Callable, Optional, Tuple

from fastapi import Request, Response
from fastapi.routing import APIRoute
from starlette.middleware.base import BaseHTTPMiddleware

from faultmaven.api.exception_handlers import record_logged_failure
from faultmaven.api.loggable_path import loggable_path
from faultmaven.api.middleware.client_ip import (
    parse_trusted_proxies,
    resolve_client_ip_once,
)
from faultmaven.api.middleware.principal import read_request_principal
from faultmaven.config.protection import get_trusted_proxies
from faultmaven.exceptions import is_database_unavailable
from faultmaven.infrastructure.health.sla_tracker import sla_tracker
from faultmaven.infrastructure.logging.config import get_logger
from faultmaven.infrastructure.logging.coordinator import LoggingCoordinator
from faultmaven.infrastructure.shims import request_counter, request_duration
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.loggable_key import loggable_id

logger = get_logger(__name__)


def _endpoint_label(request: Request) -> str:
    """Bounded-cardinality endpoint label: the matched API route's template.

    Uses the route's path pattern (e.g. /api/v1/cases/{case_id}), never the
    raw URL path — raw paths embed IDs and would explode label cardinality
    (see FORBIDDEN_LABELS in metrics_exporters/prometheus.py). Requests that
    match no API route collapse into one bucket: 404s, scanners, and FastAPI's
    own documentation routes (/openapi.json, /docs, /redoc), which are plain
    Starlette routes. Decided by the route's type, not by whether
    ``scope["route"]`` is set: Starlette 1.7 began setting it for every match,
    which would otherwise count documentation traffic as the service surface.
    """
    route = request.scope.get("route")
    return route.path if isinstance(route, APIRoute) else "unmatched"


# Endpoint labels that are NOT the service surface. Byte-for-byte the set
# `faultmaven-enterprise-infra` already excludes in every API SLO recording
# rule — `endpoint!~"/health.*|/metrics.*|/readiness.*|unmatched"` — and a
# PromQL `=~` is fully anchored, so `/health.*` is exactly `startswith`.
# Keeping one definition matters more than the edge cases inside it (an
# operator reading /health/sla is excluded too, which is correct: they are not
# a user of the product either).
_NON_SERVICE_ENDPOINT_PREFIXES = ("/health", "/metrics", "/readiness")


def _is_service_surface(endpoint: str) -> bool:
    """Whether this route template counts as real API traffic.

    Kubelet polls `/health` and `/readiness` on a fixed interval and
    Prometheus scrapes `/metrics`, so on any deployment those outnumber real
    requests by orders of magnitude and never fail. Feeding them to the SLA
    tracker makes both of its numbers describe the pollers instead of the API:
    a p95 of 83 ms that is the probe p95, and an availability whose
    denominator is ~97% requests that cannot 5xx, so a real error rate is
    divided by ~30 before it is compared to a 0.1% floor.

    It also makes the answer depend on the traffic MIX rather than on the
    service: the same code and the same budget read `breached` at p95=1268 ms
    in production and `meeting` at p95=83 ms 82 minutes after a restart
    (#1523). Excluded, an idle deployment reports `unknown` — which is what
    the SLO rules already say about themselves ("With only probe traffic the
    ratio is 0/0 = NaN → nothing fires ... no real traffic means no SLO
    violation").
    """
    return endpoint != "unmatched" and not endpoint.startswith(
        _NON_SERVICE_ENDPOINT_PREFIXES
    )


#: What a request line calls an actor that no verified credential named.
#: A word rather than an omission: the structured ``user_id`` is ``None``, and a
#: reader of the prose should see that the absence was DECIDED rather than that
#: the line is missing a field.
ANONYMOUS_ACTOR = "anonymous"


def _attribution_suffix(
    user_id: Optional[str],
    enterprise_id: Optional[str],
    *,
    principal_bound: bool = False,
) -> str:
    """The human-readable ``[user: …][enterprise: …]`` tail of a request line.

    Each part is omitted when there is nothing to say — including the empty
    non-tenant sentinel, which reads as nothing in prose. The structured fields
    carry the distinction between "no enterprise bound" and "no binder ran";
    the message does not have to.

    The user part has three states, not two, and they are different facts:

    * a verified subject — named;
    * ``principal_bound`` with no subject — ``anonymous``. A binder ran and the
      request carried nothing it could verify (the unauthenticated arm, and the
      single-tenant arm, which never reads the token).
    * no principal at all — silent. No binder ran, so nobody has looked; saying
      ``anonymous`` there would assert something this line cannot know.

    Args:
        user_id: The verified subject, or ``None``.
        enterprise_id: The bound enterprise, or ``None`` when no binder ran.
        principal_bound: Whether a ``RequestPrincipal`` was published at all.

    Returns:
        The tail to append to the request line's message.
    """
    if user_id:
        user_info = f" [user: {user_id}]"
    elif principal_bound:
        user_info = f" [user: {ANONYMOUS_ACTOR}]"
    else:
        user_info = ""
    enterprise_info = f" [enterprise: {enterprise_id}]" if enterprise_id else ""
    return f"{user_info}{enterprise_info}"


class LoggingMiddleware(BaseHTTPMiddleware):
    """
    Unified logging middleware using the new logging infrastructure.

    This middleware:
    - Integrates with LoggingCoordinator for request-scoped coordination
    - Uses the enhanced logging configuration for structured output
    - Prevents duplicate logging through operation tracking
    - Provides correlation IDs for request tracing
    - Records the caller's claimed session id; derives no identity from it
    - Handles errors gracefully with proper context
    """

    def __init__(self, app):
        super().__init__(app)
        self.coordinator = LoggingCoordinator()
        # The same trust policy every limiter enforces on, parsed once. Behind
        # an ingress the socket peer is the ingress pod for every request, so a
        # log line stamped with it names the proxy rather than the client and
        # forensics attribute a flood to the wrong party — while the limit that
        # refused it was applied to somebody else entirely.
        #
        # Eager is safe here: middleware instances are constructed when
        # Starlette builds the stack, which is after ``main`` has loaded
        # ``.env`` at import, so the environment is already populated
        # and immutable from then on.
        self._trusted_proxies = parse_trusted_proxies(get_trusted_proxies())
        logger.info("LoggingMiddleware initialized with session context management")

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        """
        Process request with unified logging coordination and session context.

        This method coordinates all request-level logging activities using
        the LoggingCoordinator to ensure single-point-of-truth for request
        context and prevent duplicate log entries.

        Enhanced with session context extraction and population for continuous
        user/session tracking across requests.
        """
        # Start coordinated request tracking
        start_time = time.time()

        # Extract session and business context from request. Both of these are
        # caller-supplied; neither is resolved to an account (fm#1461). The
        # session id used to be looked up in the session store and its owner
        # stamped into ``user_id``, which let any caller choose whose name the
        # access log carried.
        # Only an id of a shape we mint keeps its text: it can name a session or a
        # case, and any other text may say anything (#3621).
        claimed_session_id = await self._extract_session_id(request)
        if claimed_session_id:
            claimed_session_id = loggable_id(claimed_session_id)
        claimed_case_id = await self._extract_claimed_case_id(request)
        if claimed_case_id:
            claimed_case_id = loggable_id(claimed_case_id)
        path = loggable_path(request)

        # Initialize request context through coordinator with business context
        # HTTP-specific context goes in attributes dict
        # ``client_ip`` is the *resolved* client — the same address the limiters
        # key on — not the socket peer. The raw ``x_forwarded_for``/``x_real_ip``
        # fields logged below are kept alongside it deliberately: they record
        # what the request *claimed*, against what was *believed*.
        http_context = {
            "method": request.method,
            "path": path,
            "client_ip": resolve_client_ip_once(request, self._trusted_proxies),
            "user_agent": request.headers.get("user-agent", "unknown"),
            # Names only, never values. The SSO callback takes the IdP's
            # authorization code and the CSRF state as query parameters
            # (modules/auth/api/sso.py), so logging the query string verbatim
            # wrote a live credential into an INFO record on every sign-in —
            # the same class as fm#1156, which exception_handlers.py:1028 notes
            # cannot be caught downstream because the structlog chain has no
            # redaction processor. Which parameters were present is what
            # debugging actually needs.
            "query_param_names": sorted(request.query_params.keys()),
        }

        # Create context with both business and HTTP context
        # ``user_id`` is deliberately not passed: it is only knowable after the
        # binder has run, which is after every record this context decorates.
        # ``ClientConfig.add_request_context`` therefore stamps no ``user_id`` on
        # intra-request records, and the completed/failed line below is where the
        # verified subject appears. The two are joined by ``correlation_id``,
        # which every record carries.
        context = self.coordinator.start_request(
            claimed_session_id=claimed_session_id,
            claimed_case_id=claimed_case_id,
            attributes=http_context,
        )

        # Request context is already set by LoggingCoordinator.start_request()

        # Log request start (coordinator ensures this happens only once)
        # Include session context in log message for better traceability.
        # The start line is emitted BEFORE the route runs, so the binder has not
        # published yet and the caller's own claim is all it can say. The
        # completion and failure lines below carry the attribution, read from
        # the binding.
        session_info = (
            f" [claimed session: {claimed_session_id}]" if claimed_session_id else ""
        )

        # Reduce verbosity for heartbeat requests to prevent log spam
        is_heartbeat = request.url.path.endswith("/heartbeat")
        start_log_level = "debug" if is_heartbeat else "info"

        LoggingCoordinator.log_once(
            operation_key=f"request_start:{context.correlation_id}",
            logger=logger,
            level=start_log_level,
            message=f"Request started: {request.method} {path}{session_info}",
            method=request.method,
            path=path,
            # Read from the dict we just built, not from context.attributes.
            # start_request takes **initial_context, so the `attributes=` kwarg
            # lands as an attribute literally named "attributes" —
            # context.attributes is {"attributes": {...}}, and every
            # .get("client_ip", "unknown") here fell through to its default. The
            # request-start line has therefore been naming "unknown" as the
            # client on every request, which is the forensics failure the
            # client_ip work set out to fix, in a different line.
            query_param_names=http_context["query_param_names"],
            client_ip=http_context["client_ip"],
            user_agent=http_context["user_agent"],
            correlation_id=context.correlation_id,
            claimed_session_id=claimed_session_id,
            # Nothing is verified yet at the start line — the binder is a route
            # dependency and has not run. The field is present and null rather
            # than missing so the three request lines share one shape.
            user_id=None,
            claimed_case_id=claimed_case_id,
            x_forwarded_for=request.headers.get("x-forwarded-for", "none"),
            x_real_ip=request.headers.get("x-real-ip", "none"),
            content_length=request.headers.get("content-length", "none"),
        )

        try:
            # Process request
            response = await call_next(request)

            # Calculate duration
            duration = time.time() - start_time

            endpoint = _endpoint_label(request)

            # Feed the SLA tracker: 5xx counts against availability, 4xx is a
            # served (client-side) outcome. Probe and scanner traffic is left
            # out — see _is_service_surface.
            if _is_service_surface(endpoint):
                sla_tracker.record_request_metrics(
                    "api", duration * 1000.0, success=response.status_code < 500
                )

            # Prometheus HTTP metrics (no-ops when metrics are disabled). These
            # DO carry every request: the label is per route template, so the
            # probe/non-probe split is made by the query rather than at
            # recording time, and excluding them here would take away the
            # probe-latency series an operator may legitimately want.
            request_counter.labels(
                method=request.method,
                endpoint=endpoint,
                status_code=str(response.status_code),
            ).inc()
            request_duration.labels(method=request.method, endpoint=endpoint).observe(
                duration
            )

            # No per-request latency verdict is emitted here, deliberately
            # (#1346). Request duration is published to the histogram three
            # lines above, per route template, and that is the whole latency
            # signal: `FaultMavenAPIHighLatency` alerts on a p95 recording rule
            # derived from `http_request_duration_seconds_bucket`, and the
            # "Request completed" line below already carries `duration_seconds`
            # on EVERY request for anyone reading logs.
            #
            # What used to be here compared `duration` against a single
            # `api: 0.1` constant and logged "Slow request detected" at
            # WARNING. Every investigation turn makes at least one LLM call —
            # measured 5.9s to 15.0s on healthy turns against a real case, and
            # 27-34ms for /health — so one number cannot serve both
            # populations, and 100ms fired on all healthy traffic on the
            # product's main path. A WARNING that fires on every turn is
            # indistinguishable from a real regression, which is what made a
            # latency regression invisible. A percentile is the right
            # instrument for this and a per-event log line cannot express one.

            # Determine log level based on request type and status
            # Reduce verbosity for heartbeat 404s to prevent log spam
            is_heartbeat_404 = (
                request.url.path.endswith("/heartbeat") and response.status_code == 404
            )
            log_level = "debug" if is_heartbeat_404 else "info"

            # Who the request was actually bound to. Available only now: the
            # binder is a route dependency, so it has run by the time call_next
            # returns.
            (
                bound_user_id,
                enterprise_id,
                organization_id,
                principal_bound,
            ) = self._bound_attribution(request)

            # Log completion (coordinator ensures this happens only once)
            LoggingCoordinator.log_once(
                operation_key=f"request_complete:{context.correlation_id}",
                logger=logger,
                level=log_level,
                message=f"Request completed: {request.method} {path}{session_info}"
                f"{_attribution_suffix(bound_user_id, enterprise_id, principal_bound=principal_bound)} "
                f"-> {response.status_code} in {duration:.3f}s",
                method=request.method,
                path=path,
                status_code=response.status_code,
                duration_seconds=duration,
                response_size=response.headers.get("content-length", "unknown"),
                correlation_id=context.correlation_id,
                claimed_session_id=claimed_session_id,
                user_id=bound_user_id,
                enterprise_id=enterprise_id,
                organization_id=organization_id,
                claimed_case_id=claimed_case_id,
            )

            # Add correlation header to response
            response.headers["X-Correlation-ID"] = context.correlation_id

            # Generate request summary through coordinator
            summary = self.coordinator.end_request()

            # Log final request summary
            if summary:
                logger.info(
                    f"Request summary: {summary['operations_logged']} operations logged, "
                    f"{summary['errors_encountered']} errors, "
                    f"{summary['performance_violations']} performance violations",
                    extra=summary,
                )

            return response

        except Exception as e:
            # Calculate duration for failed requests
            duration = time.time() - start_time

            endpoint = _endpoint_label(request)

            # Unhandled exception = failed request for SLA purposes, on the
            # same surface the success path records (see _is_service_surface).
            # A probe that throws is a real fault, but it is the component
            # monitor's to report: counting it here would put the pollers back
            # in the denominator, and one exception among thousands of probe
            # 200s is diluted to invisibility anyway.
            if _is_service_surface(endpoint):
                sla_tracker.record_request_metrics(
                    "api", duration * 1000.0, success=False
                )

            # Unhandled exceptions surface as 500s, a database failure as the
            # 503 ``internal_server_error_handler`` answers it with (#2670)
            request_counter.labels(
                method=request.method,
                endpoint=endpoint,
                status_code="503" if is_database_unavailable(e) else "500",
            ).inc()
            request_duration.labels(method=request.method, endpoint=endpoint).observe(
                duration
            )

            # Ask BEFORE recording. should_log_error("api") is
            # `layer not in layer_errors`, and add_layer_error puts "api"
            # there — so recording first made the predicate answer False on
            # every request and this ERROR record unreachable. The two call
            # sites in infrastructure/logging/unified.py have always done it in
            # this order, which is why no test caught it.
            if context.error_context:
                should_log = context.error_context.should_log_error("api")
                context.error_context.add_layer_error("api", e)

                # Only log if this layer should handle it (prevents cascade)
                if should_log:
                    # An unhandled exception is raised by the ROUTE, so the
                    # binder has already published: the 500 names its principal
                    # exactly as the completion line does.
                    (
                        bound_user_id,
                        enterprise_id,
                        organization_id,
                        principal_bound,
                    ) = self._bound_attribution(request)
                    LoggingCoordinator.log_once(
                        operation_key=f"request_error:{context.correlation_id}",
                        logger=logger,
                        level="error",
                        message=f"Request failed: {request.method} {path}{session_info}"
                        f"{_attribution_suffix(bound_user_id, enterprise_id, principal_bound=principal_bound)} "
                        f"after {duration:.3f}s: {exception_log_name(e)}",
                        method=request.method,
                        path=path,
                        duration_seconds=duration,
                        error=exception_log_name(e),
                        error_type=type(e).__name__,
                        correlation_id=context.correlation_id,
                        claimed_session_id=claimed_session_id,
                        user_id=bound_user_id,
                        enterprise_id=enterprise_id,
                        organization_id=organization_id,
                        claimed_case_id=claimed_case_id,
                    )

            # Generate request summary even for failed requests
            summary = self.coordinator.end_request()

            # Log final error summary
            if summary:
                logger.error(
                    f"Failed request summary: {summary['operations_logged']} operations logged, "
                    f"{summary['errors_encountered']} errors encountered",
                    extra=summary,
                    exc_info=True,
                )

            # The 500 is built outside this middleware, after the request's
            # context has ended, so it is handed the id here: the response then
            # names the id this failure was just logged under, and is not
            # logged a second time under none (#2294).
            record_logged_failure(request, context.correlation_id)

            # Re-raise the exception to maintain FastAPI error handling
            raise

    def _bound_attribution(
        self, request: Request
    ) -> Tuple[Optional[str], Optional[str], Optional[str], bool]:
        """``(user_id, enterprise_id, organization_id, principal_bound)``.

        Read from the ``RequestPrincipal`` the tenancy binder published, which is
        the **only** source of an actor here. There is no fallback: a request
        whose principal names nobody is recorded as naming nobody (fm#1461).
        What used to fill that gap was the owner of a caller-supplied session id,
        which meant the caller chose the name.

        Two absences are still kept apart, because they are different facts:

        * **No principal at all** — no binder ran, because the request matched no
          route or a middleware answered above the router. Nothing is known:
          ``principal_bound`` is ``False`` and the enterprise is ``None``.
        * **A principal naming no user** — the single-tenant arm, which never
          reads the token, and the unauthenticated arm. Somebody looked and found
          nobody: ``principal_bound`` is ``True``, so the line reads
          ``[user: anonymous]``, and the enterprise it bound is a fact and is
          reported.

        Args:
            request: The request whose route dependency has now run.

        Returns:
            The three identifiers to stamp on the completion / failure line, and
            whether a binder ran at all.
        """
        principal = read_request_principal(request)
        if principal is None:
            return None, None, None, False
        return (
            principal.user_id,
            principal.enterprise_id,
            principal.organization_id,
            True,
        )

    async def _extract_session_id(self, request: Request) -> Optional[str]:
        """The session id the caller claims, from whichever channel carries it.

        Every one of the three channels is filled in by the caller, so the
        returned value is an assertion and nothing more. It is logged as
        ``claimed_session_id`` and is **never** resolved to an account: doing
        that is what let a caller pick whose name the access log carried
        (fm#1461). ``api/middleware/idempotency.py`` reasons about the same
        property for the same header.

        Priority:
        1. Header: ``X-Session-ID``
        2. Query parameter: ``session_id``
        3. Request body: ``session_id`` field (using non-consuming method)

        Args:
            request: FastAPI request object

        Returns:
            The claimed session id if the caller supplied one, else ``None``.
        """
        try:
            # 1. Check header
            if session_id := request.headers.get("x-session-id"):
                return session_id

            # 2. Check query parameters
            if session_id := request.query_params.get("session_id"):
                return session_id

            # 3. Check request body for POST/PUT/PATCH requests
            if request.method in ["POST", "PUT", "PATCH"]:
                # Optimization: Only parse JSON if content-type is application/json
                # This prevents buffering large file uploads (multipart/form-data) into memory
                content_type = request.headers.get("content-type", "")
                if "application/json" in content_type:
                    try:
                        # Use request.json() which handles body parsing correctly without consuming the stream
                        # This is the proper FastAPI way to access request body
                        data = await request.json()
                        if isinstance(data, dict) and (
                            session_id := data.get("session_id")
                        ):
                            return session_id
                    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
                        # Invalid JSON, encoding, or empty body - continue without session context
                        pass

        except Exception as e:
            # Log error but don't fail the request
            logger.warning(f"Failed to extract session_id: {exception_log_name(e)}")

        return None

    async def _extract_claimed_case_id(self, request: Request) -> Optional[str]:
        """
        The case id the request names: a header, a query parameter or a body field.

        Unverified, so it is logged as ``claimed_case_id`` (#2268).

        Args:
            request: FastAPI request object

        Returns:
            the case id the request names, or None
        """
        try:
            # Check header (support legacy X-Investigation-ID for compatibility)
            if case_id := request.headers.get("x-case-id"):
                return case_id
            legacy = request.headers.get("x-investigation-id")
            if legacy:
                return legacy

            # Check query parameters
            if case_id := request.query_params.get("case_id"):
                return case_id
            # Legacy investigation_id support
            if legacy_id := request.query_params.get("investigation_id"):
                return legacy_id

            # Check request body for POST/PUT/PATCH requests
            if request.method in ["POST", "PUT", "PATCH"]:
                # Optimization: Only parse JSON if content-type is application/json
                # This prevents buffering large file uploads (multipart/form-data) into memory
                content_type = request.headers.get("content-type", "")
                if "application/json" in content_type:
                    try:
                        # Use request.json() which handles body parsing correctly without consuming the stream
                        data = await request.json()

                        if isinstance(data, dict):
                            if case_id := data.get("case_id"):
                                return case_id
                            # Legacy investigation_id support
                            if legacy_id := data.get("investigation_id"):
                                return legacy_id

                    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
                        # Invalid JSON, encoding, or empty body - continue without case context
                        pass

        except Exception as e:
            logger.warning(
                f"Failed to extract the claimed case id: {exception_log_name(e)}"
            )

        return None

    # ``_get_user_id_from_session`` used to sit here. It resolved the claimed
    # session id through ``app.state.session_service`` and returned
    # ``session.user_id``, which ``_bound_attribution`` stamped into the access
    # log whenever the principal named nobody — so an unauthenticated request
    # carrying somebody else's session id was recorded against that somebody
    # (fm#1461). It had no other caller. Deleted rather than left unused: an
    # unused resolver is an invitation to wire it back in.
