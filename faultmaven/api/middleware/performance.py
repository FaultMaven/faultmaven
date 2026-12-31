"""
Performance Tracking Middleware

Provides request-level performance tracking with minimal overhead
and integration with the monitoring framework.
"""

import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Sequence

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

from faultmaven.api.exception_handlers import internal_server_error_handler
from faultmaven.api.loggable_path import route_template
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.serialization import to_json_compatible

from ...infrastructure.logging.coordinator import LoggingCoordinator
from ...infrastructure.observability.alerting import alert_manager
from ...infrastructure.observability.apm_integration import apm_integration
from ...infrastructure.observability.apm_metrics import metrics_collector
from .client_ip import parse_trusted_proxies, resolve_client_ip_once


class PerformanceTrackingMiddleware(BaseHTTPMiddleware):
    """Middleware for tracking request performance with minimal overhead."""

    def __init__(
        self,
        app,
        service_name: str = "faultmaven_api",
        trusted_proxies: Optional[Sequence[str]] = None,
    ):
        """Initialize performance tracking middleware.

        Args:
            app: FastAPI application
            service_name: Service name for metrics
            trusted_proxies: addresses/CIDRs whose forwarding headers may be
                believed when labelling a request with a client address. The
                default — none — means the socket peer is used and headers are
                ignored, matching ``ProtectionSettings.trusted_proxies``.
        """
        super().__init__(app)
        self.service_name = service_name
        self.trusted_proxies = parse_trusted_proxies(trusted_proxies)
        self.logger = logging.getLogger(__name__)

        # Performance thresholds for different endpoint types
        self.endpoint_thresholds = {
            "/health": 100.0,  # Health checks should be very fast
            "/health/": 100.0,
            "/api/v1/cases": 5000.0,  # Case endpoints can be slower
            "/api/v1/data": 2000.0,  # Data endpoints moderate
            "/api/v1/knowledge": 3000.0,  # Knowledge endpoints moderate
            "/api/v1/session": 500.0,  # Session endpoints should be fast
        }

        # Track request statistics
        self.request_count = 0
        self.total_duration = 0.0
        self.error_count = 0

    async def dispatch(self, request: Request, call_next):
        """Process request with performance tracking.

        Args:
            request: Incoming HTTP request
            call_next: Next middleware in chain

        Returns:
            HTTP response with performance headers
        """
        # Start timing
        start_time = time.time()
        start_timestamp = datetime.now(timezone.utc)

        # Extract request information
        method = request.method
        path = request.url.path
        user_agent = request.headers.get("user-agent", "unknown")
        client_ip = self._get_client_ip(request)

        # Determine endpoint category for thresholds
        endpoint_category = self._categorize_endpoint(path)
        expected_threshold = self._get_threshold_for_endpoint(path)

        # Initialize request context if not exists
        coordinator = LoggingCoordinator()
        request_context = coordinator.get_context()

        # Track request start
        self.request_count += 1

        response = None
        error = None
        status_code = 500

        try:
            # Process request
            response = await call_next(request)
            status_code = response.status_code

        except Exception as e:
            error = e
            status_code = 500
            self.error_count += 1

            # The app's one 500 for an unhandled exception, the one main.py
            # registers. Answered here rather than re-raised, so the 500 still
            # passes out through CORS; it names the request's correlation id
            # and logs the exception only if LoggingMiddleware did not (#2294).
            #
            # Safe in place, and allowlisted as such in
            # ``tests/unit/api/test_api_surface_error_text_not_echoed.py``: the
            # handler takes the exception only to log it, and its body is a
            # static message plus the request's ids.
            response = await internal_server_error_handler(request, e)
            # Recorded as answered: a database failure is its 503 (#2670).
            status_code = response.status_code

        finally:
            # Calculate timing
            end_time = time.time()
            duration_ms = (end_time - start_time) * 1000
            self.total_duration += duration_ms

            # Determine if request was successful
            is_success = 200 <= status_code < 400 and error is None
            is_error = status_code >= 400 or error is not None

            # Record performance metrics
            await self._record_performance_metrics(
                request_ids=self._request_ids(request, response),
                method=method,
                path=route_template(request),
                endpoint_category=endpoint_category,
                duration_ms=duration_ms,
                status_code=status_code,
                is_success=is_success,
                client_ip=client_ip,
                user_agent=user_agent,
                expected_threshold=expected_threshold,
            )

            # Add performance headers to response. Not ``X-Request-ID``:
            # RequestIdMiddleware owns it, and an id set here replaced the one
            # on the request's log lines on every response (#2294).
            if response:
                response.headers["X-Response-Time"] = f"{duration_ms:.2f}ms"
                response.headers["X-Performance-Category"] = endpoint_category

                # Add performance warning if slow
                if duration_ms > expected_threshold:
                    response.headers["X-Performance-Warning"] = "slow_response"

        return response

    def _get_client_ip(self, request: Request) -> str:
        """Extract client IP address from request.

        Uses the same trusted-proxy rule as the rate limiter. This is
        observability rather than enforcement, so a spoofed value here bought
        an attacker mislabelled metrics rather than a bypassed limit — but it
        was a byte-for-byte copy of the resolver that *did* gate enforcement,
        and leaving a second copy of it in the tree is how the next call site
        inherits the defect.

        Args:
            request: HTTP request

        Returns:
            Client IP address
        """
        return resolve_client_ip_once(request, self.trusted_proxies)

    def _categorize_endpoint(self, path: str) -> str:
        """Categorize endpoint for performance tracking.

        Args:
            path: Request path

        Returns:
            Endpoint category
        """
        if path.startswith("/health"):
            return "health"
        elif path.startswith("/api/v1/cases"):
            return "cases"
        elif path.startswith("/api/v1/data"):
            return "data"
        elif path.startswith("/api/v1/knowledge"):
            return "knowledge"
        elif path.startswith("/api/v1/session"):
            return "session"
        elif path.startswith("/docs") or path.startswith("/redoc"):
            return "docs"
        elif path.startswith("/"):
            return "root"
        else:
            return "other"

    def _get_threshold_for_endpoint(self, path: str) -> float:
        """Get performance threshold for endpoint.

        Args:
            path: Request path

        Returns:
            Expected response time threshold in milliseconds
        """
        # Check exact matches first
        for endpoint_prefix, threshold in self.endpoint_thresholds.items():
            if path.startswith(endpoint_prefix):
                return threshold

        # Default threshold
        return 1000.0

    @staticmethod
    def _request_ids(request: Request, response: Optional[Response]) -> Dict[str, str]:
        """The ids the request was served under, to label its metrics with.

        This middleware mints none. The ``req_<micros>`` id it used to mint
        named nothing a log query finds, and the ``X-Request-ID`` it set
        overwrote ``RequestIdMiddleware``'s on every response (#2294).

        - ``correlation_id``: the id on every log line of the request.
          ``LoggingMiddleware``, inside this one, sets it on every response it
          returns, and the 500 for an unhandled exception carries it too.
        - ``request_id``: ``RequestIdMiddleware``'s id, where that ran.
        """
        ids: Dict[str, str] = {}
        correlation_id = (
            response.headers.get("X-Correlation-ID") if response is not None else None
        )
        if correlation_id:
            ids["correlation_id"] = correlation_id
        request_id = getattr(request.state, "request_id", None)
        if request_id:
            ids["request_id"] = request_id
        return ids

    async def _record_performance_metrics(
        self,
        request_ids: Dict[str, str],
        method: str,
        path: str,
        endpoint_category: str,
        duration_ms: float,
        status_code: int,
        is_success: bool,
        client_ip: str,
        user_agent: str,
        expected_threshold: float,
    ) -> None:
        """Record comprehensive performance metrics.

        Args:
            request_ids: The request's ids (``_request_ids``)
            method: HTTP method
            path: The matched route's template, or ``unmatched``
            endpoint_category: Categorized endpoint type
            duration_ms: Request duration in milliseconds
            status_code: HTTP status code
            is_success: Whether request was successful
            client_ip: Client IP address
            user_agent: User agent string
            expected_threshold: Expected response time threshold
        """
        try:
            # Record in metrics collector
            metrics_collector.record_performance_metric(
                component="api",
                operation=f"{method.lower()}_request",
                duration_ms=duration_ms,
                success=is_success,
                metadata={
                    **request_ids,
                    "endpoint_category": endpoint_category,
                    "path": path,
                    "status_code": status_code,
                    "client_ip": client_ip,
                    "user_agent": user_agent[:100],  # Truncate user agent
                    "expected_threshold": expected_threshold,
                    "performance_ratio": duration_ms / expected_threshold,
                },
                tags={
                    "method": method,
                    "endpoint": endpoint_category,
                    "status_class": f"{status_code // 100}xx",
                    "success": str(is_success).lower(),
                },
            )

            # Record specific endpoint metrics
            metrics_collector.record_performance_metric(
                component=endpoint_category,
                operation="request",
                duration_ms=duration_ms,
                success=is_success,
                metadata={"method": method, "path": path, "status_code": status_code},
                tags={"method": method, "status_class": f"{status_code // 100}xx"},
            )

            # Record APM metrics
            apm_integration.record_operation(
                operation_name=f"{method} {path}",
                duration_ms=duration_ms,
                status="success" if is_success else "error",
                tags={
                    "http.method": method,
                    "http.path": path,
                    "http.status_code": str(status_code),
                    "endpoint.category": endpoint_category,
                },
                attributes={
                    **request_ids,
                    "client_ip": client_ip,
                    "user_agent": user_agent,
                    "performance_threshold": expected_threshold,
                    "exceeded_threshold": duration_ms > expected_threshold,
                },
            )

            # Check for performance alerts
            if duration_ms > expected_threshold:
                # Calculate how much the threshold was exceeded
                threshold_ratio = duration_ms / expected_threshold

                if threshold_ratio > 2.0:  # More than 2x expected time
                    alert_manager.evaluate_metric(
                        metric_name=f"{endpoint_category}.response_time",
                        metric_value=duration_ms,
                        metadata={
                            **request_ids,
                            "path": path,
                            "method": method,
                            "threshold_ratio": threshold_ratio,
                            "client_ip": client_ip,
                        },
                    )

            # Record error rate metrics
            error_rate_metric = 0.0 if is_success else 100.0
            metrics_collector.record_gauge_metric(
                metric_name=f"{endpoint_category}.error_rate",
                value=error_rate_metric,
                tags={"method": method, "endpoint": endpoint_category},
            )

            # Update throughput metrics
            metrics_collector.record_counter_metric(
                metric_name=f"{endpoint_category}.requests",
                value=1.0,
                tags={"method": method, "status_class": f"{status_code // 100}xx"},
            )

        except Exception as e:
            self.logger.error(
                f"Failed to record performance metrics: {exception_log_name(e)}"
            )

    def get_middleware_statistics(self) -> Dict[str, Any]:
        """Get middleware performance statistics.

        Returns:
            Dictionary with middleware statistics
        """
        avg_duration = (
            self.total_duration / self.request_count if self.request_count > 0 else 0.0
        )
        error_rate = (
            (self.error_count / self.request_count * 100)
            if self.request_count > 0
            else 0.0
        )

        return {
            "service_name": self.service_name,
            "total_requests": self.request_count,
            "total_errors": self.error_count,
            "error_rate_percentage": round(error_rate, 2),
            "average_duration_ms": round(avg_duration, 2),
            "total_duration_ms": round(self.total_duration, 2),
            "configured_thresholds": self.endpoint_thresholds,
        }


class PerformanceMetricsEndpoint:
    """Provides performance metrics endpoint for monitoring."""

    def __init__(self, middleware: PerformanceTrackingMiddleware):
        """Initialize metrics endpoint.

        Args:
            middleware: Performance tracking middleware instance
        """
        self.middleware = middleware
        self.logger = logging.getLogger(__name__)

    async def get_performance_metrics(self) -> Dict[str, Any]:
        """Get comprehensive performance metrics.

        Returns:
            Performance metrics data
        """
        try:
            # Get middleware statistics
            middleware_stats = self.middleware.get_middleware_statistics()

            # Get metrics collector data
            metrics_summary = metrics_collector.get_metrics_summary()
            dashboard_data = metrics_collector.get_dashboard_data(
                time_window_minutes=60
            )

            # Get APM integration statistics
            apm_stats = apm_integration.get_export_statistics()

            # Get alert statistics
            alert_stats = alert_manager.get_alert_statistics()

            return {
                "timestamp": to_json_compatible(datetime.now(timezone.utc)),
                "middleware": middleware_stats,
                "metrics_collector": metrics_summary,
                "dashboard": dashboard_data,
                "apm_integration": apm_stats,
                "alerting": alert_stats,
            }

        except Exception as e:
            self.logger.error(
                f"Failed to get performance metrics: {exception_log_name(e)}"
            )
            return {
                # Static: this dict is returned VERBATIM by ``GET
                # /metrics/performance``, and the arm is a broad ``except``.
                # The text is already on the ERROR line above.
                "error": "Failed to get performance metrics",
                "timestamp": to_json_compatible(datetime.now(timezone.utc)),
            }

    async def get_real_time_metrics(
        self, time_window_minutes: int = 5
    ) -> Dict[str, Any]:
        """Get real-time performance metrics.

        Args:
            time_window_minutes: Time window for metrics

        Returns:
            Real-time metrics data
        """
        try:
            dashboard_data = metrics_collector.get_dashboard_data(time_window_minutes)
            active_alerts = alert_manager.get_active_alerts()

            return {
                "timestamp": to_json_compatible(datetime.now(timezone.utc)),
                "time_window_minutes": time_window_minutes,
                "dashboard": dashboard_data,
                "active_alerts": [
                    {
                        "rule_name": alert.rule_name,
                        "severity": alert.severity.value,
                        "metric_name": alert.metric_name,
                        "metric_value": alert.metric_value,
                        "threshold_value": alert.threshold_value,
                        "triggered_at": to_json_compatible(alert.triggered_at),
                        "message": alert.message,
                    }
                    for alert in active_alerts[:10]  # Last 10 alerts
                ],
            }

        except Exception as e:
            self.logger.error(
                f"Failed to get real-time metrics: {exception_log_name(e)}"
            )
            return {
                # Static, for the same reason as the sibling above. No route
                # calls this method today — ``GET /metrics/realtime``
                # reimplements it inline — but it is a public method on the
                # class whose sibling IS wired to a route, so leaving the text
                # here just parks the leak one wiring change away.
                "error": "Failed to get real-time metrics",
                "timestamp": to_json_compatible(datetime.now(timezone.utc)),
            }
