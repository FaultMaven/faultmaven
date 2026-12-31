"""
Runtime Contract Probe Middleware

Purpose: Monitor API contract compliance in real-time
Scope: Log critical headers, status codes, and response shapes
Target: Capture first failure per test with correlation_id for fast triage

This middleware logs contract-critical data points for every request,
enabling rapid identification of contract violations in production.
"""

import json
import time
import uuid
from typing import Any, Dict, List, Optional

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from faultmaven.api.loggable_path import loggable_path
from faultmaven.infrastructure.logging.config import get_logger
from faultmaven.utils.exception_name import exception_log_name

logger = get_logger(__name__)


class ContractProbeMiddleware(BaseHTTPMiddleware):
    """
    Runtime contract compliance probe

    Logs essential contract data for triage:
    - Status codes (401 vs 500 for auth issues)
    - Critical headers (Location, X-Total-Count, Link, Retry-After)
    - Response shapes (array vs object envelope detection)
    - Correlation IDs for failure tracking
    """

    # Violations whose code starts with one of these are advisory (convention
    # drift, not a broken contract) and are logged at warning, not error.
    _ADVISORY_VIOLATION_PREFIXES = ("MISSING_PAGINATION_HEADER",)

    def __init__(
        self,
        app: ASGIApp,
        probe_enabled: bool = True,
        log_all_requests: bool = False,
        failure_sample_rate: float = 1.0,
    ):
        super().__init__(app)
        self.probe_enabled = probe_enabled
        self.log_all_requests = log_all_requests
        self.failure_sample_rate = failure_sample_rate
        self._failure_cache: Dict[str, int] = {}  # Track failure patterns

    async def dispatch(self, request: Request, call_next) -> Response:
        if not self.probe_enabled:
            return await call_next(request)

        # Generate correlation ID for this request
        correlation_id = str(uuid.uuid4())[:8]
        start_time = time.time()

        # Extract request context
        method = request.method
        path = loggable_path(request)
        query_params = dict(request.query_params) if request.query_params else {}

        # Capture pre-call request signals the violation rules need.
        # Specifically: AUTH_500_VIOLATION distinguishes "endpoint should
        # have rejected the request as unauthorized" from "endpoint
        # accepted the auth then crashed downstream" — only the first is
        # a real auth-contract violation.
        had_auth_header = bool(request.headers.get("Authorization"))

        response = await call_next(request)

        # Calculate response time
        response_time = time.time() - start_time

        # Probe contract-critical data points
        probe_data = self._extract_probe_data(
            method,
            path,
            query_params,
            response,
            correlation_id,
            response_time,
            had_auth_header=had_auth_header,
        )

        # Log contract compliance data
        self._log_contract_probe(probe_data, request, response)

        return response

    def _extract_probe_data(
        self,
        method: str,
        path: str,
        query_params: Dict[str, str],
        response: Response,
        correlation_id: str,
        response_time: float,
        had_auth_header: bool = False,
    ) -> Dict[str, Any]:
        """Extract contract-critical data points"""

        probe_data = {
            "correlation_id": correlation_id,
            "method": method,
            "path": path,
            "status_code": response.status_code,
            "response_time_ms": round(response_time * 1000, 2),
            "timestamp": time.time(),
            "had_auth_header": had_auth_header,
        }

        # Extract critical headers
        critical_headers = {}
        header_checks = {
            "Location": response.headers.get("Location"),
            "X-Total-Count": response.headers.get("X-Total-Count"),
            "Link": response.headers.get("Link"),
            "Retry-After": response.headers.get("Retry-After"),
            "Content-Type": response.headers.get("Content-Type"),
        }

        for header_name, header_value in header_checks.items():
            if header_value is not None:
                critical_headers[header_name] = header_value

        probe_data["headers"] = critical_headers

        # Analyze response body shape for contract violations
        if hasattr(response, "body") and response.body:
            try:
                # For FastAPI, we need to get body differently in middleware
                # This is a simplified approach - in production you'd want more robust body extraction
                content_type = response.headers.get("Content-Type", "")
                if "application/json" in content_type:
                    probe_data["response_shape"] = self._analyze_response_shape(
                        response
                    )
            except Exception as e:
                logger.debug(
                    f"Could not analyze response shape: {exception_log_name(e)}"
                )

        # Detect contract violations
        violations = self._detect_violations(probe_data, path, method, query_params)
        if violations:
            probe_data["contract_violations"] = violations

        return probe_data

    def _analyze_response_shape(self, response: Response) -> Dict[str, Any]:
        """Analyze response body shape for contract compliance"""
        try:
            # This is a simplified approach - extracting response body in middleware
            # is complex in FastAPI/Starlette. In production, you'd want to use
            # a response interceptor or modify the endpoint handlers directly.

            return {
                "content_type": response.headers.get("Content-Type"),
                "content_length": response.headers.get("Content-Length", "unknown"),
                "is_json": "application/json"
                in response.headers.get("Content-Type", ""),
                # Body content analysis would require more complex middleware setup
            }
        except Exception as e:
            logger.debug(f"Response shape analysis failed: {exception_log_name(e)}")
            # Safe in place, and allowlisted as such in
            # ``tests/unit/api/test_api_surface_error_text_not_echoed.py``:
            # the dict this lands in is ``probe_data``, whose only consumer is
            # ``_log_contract_probe``. Nothing in this middleware writes to the
            # response — ``dispatch`` returns the downstream ``response``
            # object untouched — and it holds the class chain, never the
            # text, because that consumer logs it (principles §7 rule 1).
            return {"analysis_error": exception_log_name(e)}

    def _detect_violations(
        self,
        probe_data: Dict[str, Any],
        path: str,
        method: str,
        query_params: Dict[str, str],
    ) -> List[str]:
        """Detect common contract violations"""
        violations = []
        status_code = probe_data["status_code"]
        headers = probe_data.get("headers", {})

        # Critical violation: 500 for an UNAUTHENTICATED request to a
        # protected endpoint. The middleware should have rejected this
        # with 401 before reaching the handler. A 500 here means an
        # auth-contract bug.
        #
        # Previously this rule fired on ANY 500 against /cases or
        # /sessions paths, conflating downstream errors (e.g. milestone-
        # engine MilestoneEngineError on the turns endpoint) with auth
        # violations. Tightened on 2026-05-01 to require absence of an
        # Authorization header — authenticated 500s are downstream
        # errors, not auth-contract bugs.
        if (
            status_code == 500
            and not probe_data.get("had_auth_header")
            and any(auth_path in path for auth_path in ["/cases", "/sessions"])
        ):
            violations.append(
                "AUTH_500_VIOLATION: Protected endpoint returned 500 for "
                "unauthenticated request, should be 401/403"
            )

        # Critical violation: Missing Location header on 201/202
        if status_code in [201, 202]:
            location = headers.get("Location")
            if not location:
                violations.append(
                    f"MISSING_LOCATION_HEADER: {status_code} response missing Location header"
                )
            elif location in ["null", "", None]:
                violations.append(
                    f"NULL_LOCATION_HEADER: {status_code} response has null/empty Location header"
                )

        # Critical violation: Missing Retry-After on 202
        if status_code == 202 and not headers.get("Retry-After"):
            violations.append(
                "MISSING_RETRY_AFTER: 202 response missing Retry-After header"
            )

        # Critical violation: Missing pagination headers on list endpoints
        # Detect pagination by checking for limit/offset query parameters
        has_pagination_params = "limit" in query_params or "offset" in query_params
        is_list_endpoint = method == "GET" and has_pagination_params

        if is_list_endpoint and status_code == 200:
            if not headers.get("X-Total-Count"):
                violations.append(
                    "MISSING_PAGINATION_HEADER: List endpoint missing X-Total-Count header"
                )

        return violations

    def _log_contract_probe(
        self, probe_data: Dict[str, Any], request: Request, response: Response
    ):
        """Log contract probe data for triage"""

        status_code = probe_data["status_code"]
        path = probe_data["path"]
        correlation_id = probe_data["correlation_id"]
        violations = probe_data.get("contract_violations", [])

        # Always log violations
        if violations:
            failure_key = f"{probe_data['method']}:{path}:{status_code}"

            # Sample failures to avoid log spam
            if failure_key not in self._failure_cache:
                self._failure_cache[failure_key] = 0

            self._failure_cache[failure_key] += 1

            # Severity split: a missing Location/Retry-After header is a genuine
            # broken contract (error). A missing X-Total-Count is an advisory
            # convention drift — the body still carries the total — so it should
            # not pollute error logs. Log at error only when a non-advisory
            # violation is present.
            is_critical = any(
                not v.startswith(self._ADVISORY_VIOLATION_PREFIXES) for v in violations
            )
            first_occurrence_log = logger.error if is_critical else logger.warning

            if self._failure_cache[failure_key] == 1:  # Log first occurrence
                first_occurrence_log(
                    f"CONTRACT_VIOLATION [{correlation_id}] {probe_data['method']} {path} -> {status_code}",
                    extra={
                        "correlation_id": correlation_id,
                        "contract_violations": violations,
                        "probe_data": probe_data,
                        "request_info": {
                            "method": probe_data["method"],
                            "path": path,
                            "user_agent": request.headers.get("User-Agent"),
                        },
                    },
                )
            elif (
                self._failure_cache[failure_key] % 10 == 0
            ):  # Log every 10th occurrence
                logger.warning(
                    f"CONTRACT_VIOLATION_RECURRING [{correlation_id}] {failure_key} (count: {self._failure_cache[failure_key]})"
                )

        # Log all requests if configured (for debugging)
        elif self.log_all_requests:
            logger.info(
                f"CONTRACT_PROBE [{correlation_id}] {probe_data['method']} {path} -> {status_code} ({probe_data['response_time_ms']}ms)",
                extra={"probe_data": probe_data},
            )

    def get_failure_summary(self) -> Dict[str, Any]:
        """Get summary of detected failures for monitoring dashboard"""
        return {
            "total_failure_patterns": len(self._failure_cache),
            "failure_counts": dict(self._failure_cache),
            "timestamp": time.time(),
        }


# Health check endpoint for contract probe status
async def get_contract_probe_health() -> Dict[str, Any]:
    """Health check for contract probe middleware"""
    return {
        "service": "contract_probe_middleware",
        "status": "healthy",
        "timestamp": time.time(),
        "description": "Runtime API contract compliance monitoring",
    }
