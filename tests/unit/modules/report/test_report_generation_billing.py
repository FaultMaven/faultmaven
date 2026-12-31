"""Billing/quota exhaustion handling in report generation.

Regression for tracking issue #547: report generation generates each report
type in a loop and *swallows* per-report failures (`continue`) so a partial
failure still returns the reports that succeeded. But a billing/quota
exhaustion is permanent and affects every type — swallowing it surfaced a
misleading "no reports generated" 400 instead of telling the user the AI
provider is out of credits. The service must now abort and propagate billing as
a ServiceException carrying `error_code=QUOTA_EXHAUSTED`, which the route maps to
402 (same contract as the /turns endpoint).
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
from faultmaven.exceptions import (
    QUOTA_EXHAUSTED,
    LLMException,
    ServiceException,
    ValidationException,
)
from faultmaven.modules.case.domain.owned_models.report import ReportType
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)


def _make_service():
    # lock_manager=None → generate path runs the loop without lock; the
    # per-report loop in _generate_reports_locked is what we exercise.
    return ReportGenerationService(
        case_repository=AsyncMock(),
        lock_manager=None,
        pii_redactor=None,
    )


def _make_case():
    case = MagicMock()
    case.case_id = "case_abc123def456"
    # The route compares the case's enterprise against the request binding
    # directly, so a MagicMock attribute here reads as "another enterprise" and
    # the call is refused before it reaches the mapping under test.
    case.enterprise_id = STANDALONE_ENTERPRISE_ID
    case.archived_at = None
    return case


@pytest.mark.asyncio
async def test_billing_aborts_and_propagates_quota_exhausted():
    """A billing error on the first report type aborts the loop and raises a
    ServiceException tagged QUOTA_EXHAUSTED — it is NOT swallowed."""
    service = _make_service()
    service._generate_single_report = AsyncMock(
        side_effect=LLMException(
            "You exceeded your current quota, please check your plan and billing details",
            status_code=429,
        )
    )

    with pytest.raises(ServiceException) as exc:
        await service._generate_reports_locked(
            _make_case(), [ReportType.RESOLUTION_SUMMARY, ReportType.RUNBOOK]
        )

    assert (exc.value.details or {}).get("error_code") == QUOTA_EXHAUSTED
    # Aborted on the first type — did not try the second against a dead provider.
    assert service._generate_single_report.await_count == 1


@pytest.mark.asyncio
async def test_non_billing_error_is_still_swallowed_then_validation_error():
    """A transient/non-billing failure keeps the existing partial-failure
    behavior: swallow-and-continue, and if nothing was produced raise a
    ValidationException (→ 400), not a billing 402."""
    service = _make_service()
    service._generate_single_report = AsyncMock(
        side_effect=RuntimeError("transient glitch")
    )

    with pytest.raises(ValidationException):
        await service._generate_reports_locked(
            _make_case(), [ReportType.RESOLUTION_SUMMARY, ReportType.RUNBOOK]
        )

    # Both types were attempted (swallow-and-continue), unlike the billing abort.
    assert service._generate_single_report.await_count == 2


class TestGenerateReportRouteMapsBillingTo402:
    """The generate_report route maps a QUOTA_EXHAUSTED ServiceException to 402
    Payment Required (x-error-code: QUOTA_EXHAUSTED), same as /turns."""

    @staticmethod
    async def _call(service_error):
        from fastapi import HTTPException  # noqa: F401

        from faultmaven.modules.report.api.routes import generate_report

        request = MagicMock()
        request.report_types = [MagicMock(value="resolution_summary")]
        case_service = MagicMock()
        case_service.get_case = AsyncMock(return_value=_make_case())
        case_service.require_case = AsyncMock(
            return_value=case_service.get_case.return_value
        )
        generation_service = MagicMock()
        generation_service.generate_reports = AsyncMock(side_effect=service_error)
        current_user = MagicMock()
        current_user.user_id = "test-user-123"

        return await generate_report(
            raw_request=MagicMock(),
            request=request,
            case_id="case_abc123def456",
            current_user=current_user,
            case_service=case_service,
            generation_service=generation_service,
        )

    @pytest.mark.asyncio
    async def test_billing_maps_to_402(self):
        from fastapi import HTTPException

        billing = ServiceException(
            "Report generation failed: AI provider is out of quota or credits",
            details={"error_code": QUOTA_EXHAUSTED},
        )
        with pytest.raises(HTTPException) as exc:
            await self._call(billing)

        assert exc.value.status_code == 402
        assert exc.value.headers["x-error-code"] == QUOTA_EXHAUSTED
        assert "Retry-After" not in exc.value.headers

    @pytest.mark.asyncio
    async def test_billing_maps_to_402_without_the_details_copy(self):
        """#552 item 2: a wrap that links its cause but does not copy
        ``error_code`` into ``details`` still reaches 402. The route's
        predicate used to read ``details`` only, so this answered 500."""
        from fastapi import HTTPException

        try:
            raise LLMException(
                "You exceeded your current quota, please check your plan and "
                "billing details",
                status_code=429,
            )
        except LLMException as cause:
            billing = ServiceException("Report generation failed")
            billing.__cause__ = cause

        with pytest.raises(HTTPException) as exc:
            await self._call(billing)

        assert exc.value.status_code == 402
        assert exc.value.headers["x-error-code"] == QUOTA_EXHAUSTED

    @pytest.mark.asyncio
    async def test_generic_service_error_still_500(self):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            await self._call(ServiceException("disk on fire"))

        assert exc.value.status_code == 500

    @pytest.mark.asyncio
    async def test_generic_service_error_500_does_not_echo_the_exception(self):
        """The 500 arm answers a static sentence, not ``str(e)`` (#1400).

        ``ServiceException`` is a wrapper: the case module's guard documents it
        carrying SQLAlchemy statement and table names, and ``host:port`` on a
        Redis failure. This arm was the last 500 in the report router still
        passing it through, and the only one that never logged it.

        The class guard in
        ``tests/unit/api/test_api_surface_error_text_not_echoed.py`` pins the
        pattern across the whole API surface; this pins what a caller of THIS
        route actually receives, which source analysis cannot tell you.
        """
        from fastapi import HTTPException

        internal = (
            "(psycopg2.OperationalError) FATAL: relation "
            'sqlalchemy table "reports" does not exist at db.internal:5432'
        )
        with pytest.raises(HTTPException) as exc:
            await self._call(ServiceException(internal))

        assert exc.value.status_code == 500
        detail = str(exc.value.detail)
        assert "psycopg2" not in detail
        assert "db.internal:5432" not in detail
        assert detail == "Failed to generate reports"
