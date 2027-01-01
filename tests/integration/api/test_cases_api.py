"""Integration tests for Case Management API (TASK-014, TASK-020).

Tests:
- POST /api/v1/cases (201 Created)
- GET /api/v1/cases/{case_id} (200 OK)
- GET /api/v1/cases/{case_id} (404 Not Found)
- GET /api/v1/cases (200 OK, list)
- GET /api/v1/cases?state=OPEN (filter)
- PATCH /api/v1/cases/{case_id} (200 OK)
- PATCH /api/v1/cases/{case_id} (403 Forbidden, wrong org)
- DELETE /api/v1/cases/{case_id} (204 No Content)
- POST /api/v1/cases/{case_id}/assign (200 OK)
- POST /api/v1/cases/{case_id}/close (200 OK)
- Missing JWT token returns 401

Note: As of TASK-020, JWT authentication is required. Legacy header authentication
(X-Organization-ID, X-User-ID) has been removed.

Note: Terminal states (RESOLVED, CLOSED) are irreversible by design. To handle case
recurrence, create a new case with a link to the original case (future enhancement).
"""

import asyncio
from datetime import datetime, timezone
from typing import Any, Dict
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import status
from httpx import ASGITransport, AsyncClient

from faultmaven.exceptions import NotFoundError
from faultmaven.main import app as main_app
from faultmaven.models.api_models import CaseSummary
from faultmaven.modules.auth.domain.models.auth import AuthenticatedUser
from faultmaven.modules.case.domain.models.case import Case
from faultmaven.modules.case.domain.models.lifecycle import CaseSeverity, CaseState

pytestmark = pytest.mark.usefixtures("uncomposed_main_app_auth_service")


@pytest.fixture
def mock_user():
    """Create a mock authenticated user for testing."""
    return AuthenticatedUser(
        user_id="user_789",
        enterprise_id="ent_456",
        email="test@example.com",
        roles=["admin"],
        permissions=["cases:read", "cases:write", "cases:delete"],
    )


@pytest.fixture
def mock_case():
    """Create a mock Case for testing.

    Note: All optional fields must be explicitly set to None (not MagicMock)
    to ensure Pydantic validation passes in CaseResponse.from_domain().
    """
    mock = MagicMock()
    mock.case_id = "case_123abc"
    # Isolation and billing are two different facts on a case (ADR-017 D1/D2):
    # ``enterprise_id`` is NOT NULL and is what every read is scoped by, while
    # ``organization_id`` is nullable attribution. Both are set explicitly
    # because a MagicMock in either slot fails the response model's validation
    # with a message about a type rather than about the fixture.
    mock.enterprise_id = "ent_456"
    mock.organization_id = "org_456"
    mock.user_id = "user_789"
    # The creator drives (ADR-020 D1): no driver assigned, so the effective
    # driver is the creator — both read as plain values, not MagicMocks.
    mock.driver_id = None
    mock.effective_driver_id = "user_789"
    mock.deleting_since = None
    mock.archived_at = None
    mock.source = "copilot"
    mock.title = "Test Case"
    mock.description = "Test Description"
    mock.state = CaseState.INQUIRY
    mock.is_terminal = False
    mock.created_at = datetime.now(timezone.utc)
    mock.updated_at = datetime.now(timezone.utc)
    # Optional fields - must be explicit to avoid MagicMock being returned
    mock.problem_verification = None
    mock.closure_reason = None
    mock.metadata = None
    mock.assigned_to = None  # Optional[str]
    mock.closed_at = None  # Optional[datetime]
    mock.severity = CaseSeverity.MEDIUM  # Used by from_domain

    # Investigation stage and progress (v2.0)
    mock.current_stage = None  # None for INQUIRY state (only set for INVESTIGATING)
    mock_progress = MagicMock()
    mock_progress.completed_milestones = []
    mock_progress.pending_milestones = ["M1", "M2", "M3"]
    mock_progress.completion_percentage = 0.0
    mock_progress.current_stage = None
    mock.progress = mock_progress

    return mock


@pytest.fixture
def mock_case_summary():
    """Create a mock CaseSummary for list endpoints."""
    now = datetime.now(timezone.utc)
    return CaseSummary(
        case_id="case_123abc",
        title="Test Case",
        state=CaseState.INQUIRY,
        created_at=now,
        updated_at=now,
        last_activity_at=now,
        user_id="user_789",
        enterprise_id="ent_456",
        current_turn=1,
        stage=None,  # INQUIRY: no investigation stage yet
        turns_without_progress=0,
        is_terminal=False,
        description="Test Case Description",
        resolved_at=None,
        closed_at=None,
        closure_reason=None,
    )


@pytest.fixture
def mock_case_service():
    """Create a mock case service."""
    service = AsyncMock()
    # Team-share enrichment on the case-detail read path (ADR-013 §D4): default to
    # no shares so CaseDetail.shared_team_ids serializes as [] not a raw AsyncMock.
    service.get_case_team_ids = AsyncMock(return_value=[])
    # No delete runs (#2510): a real bool, as the service returns, so the
    # detail read serializes as it does for a case nobody is deleting.
    service.delete_in_progress = AsyncMock(return_value=False)

    # The routes resolve the case through ``require_case`` (#2806). It mirrors
    # whatever ``get_case`` is set to answer: the case, or ``NotFoundError``
    # where ``get_case`` answers ``None``.
    async def _require_case(
        case_id, user_id=None, *, driver_only=False, creator_only=False
    ):
        case = service.get_case.return_value
        if case is None:
            raise NotFoundError("Case", case_id)
        return case

    service.require_case = AsyncMock(side_effect=_require_case)
    return service


@pytest.fixture
def mock_session_service():
    """Create a mock session service."""
    service = AsyncMock()
    return service


@pytest.fixture
def app(mock_case_service, mock_session_service, mock_user):
    """Create test application with mocked dependencies."""
    app = main_app

    # Override the case service dependency
    async def get_mock_case_service():
        return mock_case_service

    # Override the session service dependency
    async def get_mock_session_service():
        return mock_session_service

    # Override the auth dependency to return mock user
    async def get_mock_current_user():
        return mock_user

    # Import the actual dependencies used by case routes
    # Note: Case routes use wrapper functions, so we override those
    from faultmaven.api.v1.auth_dependencies import require_authentication
    from faultmaven.modules.case.api.routes.dependencies import (
        _di_get_case_service_dependency,
        _di_get_session_service_dependency,
    )

    app.dependency_overrides[_di_get_case_service_dependency] = get_mock_case_service
    app.dependency_overrides[_di_get_session_service_dependency] = (
        get_mock_session_service
    )
    app.dependency_overrides[require_authentication] = get_mock_current_user

    yield app

    # Cleanup: clear overrides after test
    app.dependency_overrides.clear()


@pytest.fixture
async def client(app):
    """Create async test client with proper lifespan handling."""
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest.fixture
def headers():
    """Standard request headers with JWT auth (mocked via dependency override)."""
    # No special headers needed since auth is mocked via dependency override
    return {}


# ============================================================
# POST /api/v1/cases Tests
# ============================================================


class TestCreateCase:
    """Tests for POST /api/v1/cases endpoint."""

    async def test_create_case_success(
        self, client, mock_case_service, mock_case, headers
    ):
        """Test successful case creation."""
        mock_case_service.create_case.return_value = mock_case

        response = await client.post(
            "/api/v1/cases",
            json={
                "title": "Test Case",
                "description": "Test Description",
                "severity": "medium",
            },
            headers=headers,
        )

        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["case_id"] == "case_123abc"
        assert data["title"] == "Test Case"
        mock_case_service.create_case.assert_called_once()

    async def test_create_case_with_metadata(
        self, client, mock_case_service, mock_case, headers
    ):
        """Test case creation with metadata."""
        mock_case.metadata = {"source": "api"}
        mock_case_service.create_case.return_value = mock_case

        response = await client.post(
            "/api/v1/cases",
            json={
                "title": "Test Case",
                "description": "Test",
                "severity": "high",
                "metadata": {"source": "api"},
            },
            headers=headers,
        )

        assert response.status_code == status.HTTP_201_CREATED

    async def test_create_case_missing_title(
        self, client, mock_case_service, mock_case, headers
    ):
        """Test case creation without title - should auto-generate title (v2.0 behavior)."""
        # Configure mock to return case with auto-generated title
        mock_case.title = "Auto-generated Title: Test"
        mock_case_service.create_case.return_value = mock_case

        response = await client.post(
            "/api/v1/cases",
            json={
                "description": "Test",
                "severity": "low",
            },
            headers=headers,
        )

        # v2.0 API: Missing title is allowed, auto-generated by service
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["title"] is not None  # Should have auto-generated title
        assert len(data["title"]) > 0  # Title should not be empty
        # Verify create_case was called with title=None (for auto-generation)
        mock_case_service.create_case.assert_called_once()
        call_args = mock_case_service.create_case.call_args
        assert call_args.kwargs["title"] is None  # Should pass None for auto-generation

    async def test_create_case_empty_title(
        self, client, mock_case_service, mock_case, headers
    ):
        """Test case creation with empty title - should auto-generate (v2.0 behavior)."""
        # Configure mock to return case with auto-generated title
        mock_case.title = "Auto-generated Title: Test"
        mock_case_service.create_case.return_value = mock_case

        response = await client.post(
            "/api/v1/cases",
            json={
                "title": "",
                "description": "Test",
                "severity": "medium",
            },
            headers=headers,
        )

        # v2.0 API: Empty title treated same as missing, auto-generated by service
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["title"] is not None
        assert len(data["title"]) > 0

    async def test_create_case_missing_authentication(
        self, mock_case_service, mock_session_service
    ):
        """Test case creation without JWT authentication returns 401."""
        # Create app WITH service mocks but WITHOUT auth override
        # This allows dependencies to resolve but auth to fail naturally
        from httpx import ASGITransport, AsyncClient

        from faultmaven.main import app as main_app
        from faultmaven.modules.case.api.routes.dependencies import (
            _di_get_case_service_dependency,
            _di_get_session_service_dependency,
        )

        app = main_app

        # Mock ONLY the services, NOT the auth
        async def get_mock_case_service():
            return mock_case_service

        async def get_mock_session_service():
            return mock_session_service

        app.dependency_overrides[_di_get_case_service_dependency] = (
            get_mock_case_service
        )
        app.dependency_overrides[_di_get_session_service_dependency] = (
            get_mock_session_service
        )

        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post(
                    "/api/v1/cases",
                    json={
                        "title": "Test",
                        "description": "Test",
                        "severity": "medium",
                    },
                )

            assert response.status_code == status.HTTP_401_UNAUTHORIZED
        finally:
            # Clean up overrides
            app.dependency_overrides.clear()

    async def test_create_case_all_severities(
        self, client, mock_case_service, mock_case, headers
    ):
        """Test case creation with all severity levels."""
        mock_case_service.create_case.return_value = mock_case

        for severity in ["low", "medium", "high", "critical"]:
            response = await client.post(
                "/api/v1/cases",
                json={
                    "title": "Test",
                    "description": "Test",
                    "severity": severity,
                },
                headers=headers,
            )
            assert response.status_code == status.HTTP_201_CREATED


# ============================================================
# GET /api/v1/cases/{case_id} Tests
# ============================================================

#: ``CaseDetail``'s keys on ``main`` before #2510 added ``deleting``.
CASE_DETAIL_KEYS_BEFORE_2510 = {
    *("case_id", "title", "description", "state", "created_at", "updated_at"),
    *("last_activity_at", "resolved_at", "closed_at", "user_id", "driver_id"),
    *("creator_display_name", "driver_display_name", "enterprise_id"),
    *("organization_id", "source", "closure_reason", "current_turn"),
    *("investigation_turn", "turns_without_progress", "current_stage"),
    *("milestones_completed", "pending_milestones", "evidence_count"),
    *("hypothesis_count", "solution_count", "is_terminal", "escalated"),
    *("shared_team_ids", "valid_next_states"),
}


class TestGetCase:
    """Tests for GET /api/v1/cases/{case_id} endpoint."""

    async def test_get_case_success(
        self, client, mock_case_service, mock_case, headers
    ):
        """Test successful case retrieval."""
        mock_case_service.get_case.return_value = mock_case

        response = await client.get(
            "/api/v1/cases/case_123abc",
            headers=headers,
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["case_id"] == "case_123abc"
        # v2.0 API passes user_id (from current_user), not a tenant id
        # Resolved through ``require_case`` against the caller (#2806).
        mock_case_service.require_case.assert_awaited_once_with(
            "case_123abc", "user_789", driver_only=False
        )

    async def test_a_case_nobody_deletes_reads_todays_keys_and_deleting_false(
        self, client, mock_case_service, mock_case, headers
    ):
        """#2510 adds ``deleting``, #3140 S4c-1 ``outcome``, #3576 ``archive``
        and ``archives_at``, and contract 19.14.0 the two runbook switches to
        the detail read, and nothing else. A case with no
        outcome record has none, one that is not archived has no ``archive``, and
        a server with no start date for archiving shows no ``archives_at``."""
        mock_case.progress.outcome = None
        mock_case_service.get_case.return_value = mock_case

        data = (await client.get("/api/v1/cases/case_123abc", headers=headers)).json()

        assert set(data) == CASE_DETAIL_KEYS_BEFORE_2510 | {
            "deleting",
            "outcome",
            "archive",
            "archives_at",
            "use_runbooks",
            "use_builtin_runbooks",
        }
        assert data["archive"] is None
        assert data["archives_at"] is None
        assert data["deleting"] is False
        assert data["outcome"] is None
        mock_case_service.delete_in_progress.assert_awaited_once_with(
            "case_123abc", "ent_456"
        )

    async def test_a_closed_case_publishes_its_records_closure_statement(
        self, client, mock_case_service, mock_case, headers
    ):
        """#3140 S4c-2a: ``outcome.closure.statement`` is the closing line
        composed from the record, its reported turns included."""
        from tests.unit.modules.report.test_closure_labels_3140_s4c1 import (
            _identified,
        )

        # The corpus builds its cases on an event loop of its own.
        record = (await asyncio.to_thread(_identified)).progress.outcome
        mock_case.progress.outcome = record.model_copy(
            update={"reported_change_turns": [5]}
        )
        mock_case_service.get_case.return_value = mock_case

        data = (await client.get("/api/v1/cases/case_123abc", headers=headers)).json()

        assert data["outcome"]["closure"]["statement"] == (
            "Case closed — a root cause was identified; no fix of it was "
            "confirmed. The user reported carrying out a proposed action (turn "
            "5); it was not registered as a fix of the identified cause. The "
            "problem was observed relieved after the mitigation (turn 7); the "
            "problem was seen again at turn 9."
        )

    async def test_get_case_not_found(self, client, mock_case_service, headers):
        """Test case not found - v2.0 API returns FastAPI standard error format."""
        mock_case_service.get_case.return_value = None

        response = await client.get(
            "/api/v1/cases/nonexistent",
            headers=headers,
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        data = response.json()
        # v2.0 API: FastAPI standard error format {"detail": "message"}
        assert "detail" in data
        assert (
            "not found" in data["detail"].lower()
            or "access denied" in data["detail"].lower()
        )

    async def test_get_case_missing_authentication(self):
        """Test get case without JWT authentication returns 401."""
        # The app with no auth override, served from this test's own loop like
        # the rest of the module, so the teardown can close what it opened.
        async with AsyncClient(
            transport=ASGITransport(app=main_app), base_url="http://test"
        ) as anonymous:
            response = await anonymous.get("/api/v1/cases/case_123")

        assert response.status_code == status.HTTP_401_UNAUTHORIZED


# ============================================================
# GET /api/v1/cases Tests (List)
# ============================================================


class TestListCases:
    """Tests for GET /api/v1/cases endpoint."""

    async def test_list_cases_success(
        self, client, mock_case_service, mock_case_summary, headers
    ):
        """Test successful case list."""
        mock_case_service.list_user_cases.return_value = ([mock_case_summary], 1)

        response = await client.get(
            "/api/v1/cases",
            headers=headers,
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "cases" in data
        assert len(data["cases"]) == 1
        assert data["cases"][0]["case_id"] == "case_123abc"

    async def test_list_cases_empty(self, client, mock_case_service, headers):
        """Test empty case list."""
        mock_case_service.list_user_cases.return_value = ([], 0)

        response = await client.get(
            "/api/v1/cases",
            headers=headers,
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["cases"] == []
        assert data["total_count"] == 0

    async def test_list_cases_with_status_filter(
        self, client, mock_case_service, mock_case_summary, headers
    ):
        """Test case list with state filter."""
        mock_case_service.list_user_cases.return_value = ([mock_case_summary], 1)

        response = await client.get(
            "/api/v1/cases?state=inquiry",
            headers=headers,
        )

        assert response.status_code == status.HTTP_200_OK
        mock_case_service.list_user_cases.assert_called_once()
        # Verify the filter object passed to list_user_cases has the state filter
        call_args = mock_case_service.list_user_cases.call_args
        filters = (
            call_args[0][1]
            if len(call_args[0]) > 1
            else call_args.kwargs.get("filters")
        )
        assert filters.state == CaseState.INQUIRY

    async def test_list_cases_with_team_filter(
        self, client, mock_case_service, mock_case_summary, headers
    ):
        """The ?team_id= query param reaches CaseListFilter.team_id (ADR-013 §D4)."""
        mock_case_service.list_user_cases.return_value = ([mock_case_summary], 1)

        response = await client.get(
            "/api/v1/cases?team_id=team_a",
            headers=headers,
        )

        assert response.status_code == status.HTTP_200_OK
        call_args = mock_case_service.list_user_cases.call_args
        filters = (
            call_args[0][1]
            if len(call_args[0]) > 1
            else call_args.kwargs.get("filters")
        )
        assert filters.team_id == "team_a"

    async def test_list_cases_with_severity_filter(
        self, client, mock_case_service, mock_case_summary, headers
    ):
        """Test case list with severity filter."""
        mock_case_service.list_user_cases.return_value = ([mock_case_summary], 1)

        response = await client.get(
            "/api/v1/cases?severity=high",
            headers=headers,
        )

        assert response.status_code == status.HTTP_200_OK
        mock_case_service.list_user_cases.assert_called_once()
        # Note: severity filter may not be implemented in current API
        # If API doesn't support severity filter, this test needs updating

    async def test_list_cases_pagination(self, client, mock_case_service, headers):
        """Test case list pagination."""
        mock_case_service.list_user_cases.return_value = ([], 0)

        response = await client.get(
            "/api/v1/cases?limit=10&offset=20",
            headers=headers,
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["limit"] == 10
        assert data["offset"] == 20

    async def test_list_cases_total_count_is_repo_total_not_page_length(
        self, client, mock_case_service, mock_case_summary, headers
    ):
        """total_count reflects the service's true total (not the page length),
        and has_more is True when the page does not reach the total."""
        # One row on the page, but 5 total matches.
        mock_case_service.list_user_cases.return_value = ([mock_case_summary], 5)

        response = await client.get(
            "/api/v1/cases?limit=2&offset=0",
            headers=headers,
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["total_count"] == 5  # true total, not len(cases)==1
        assert data["has_more"] is True  # offset(0) + len(1) < 5
        assert response.headers["X-Total-Count"] == "5"

    async def test_list_cases_has_more_false_at_last_page(
        self, client, mock_case_service, mock_case_summary, headers
    ):
        """has_more is False once offset + page length reaches the total."""
        # Final page: offset 4, one row, total 5 → 4 + 1 == 5, no more.
        mock_case_service.list_user_cases.return_value = ([mock_case_summary], 5)

        response = await client.get(
            "/api/v1/cases?limit=2&offset=4",
            headers=headers,
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["total_count"] == 5
        assert data["has_more"] is False  # 4 + 1 == 5

    async def test_list_cases_limit_validation(self, client, headers):
        """Test case list limit validation."""
        # Limit too high
        response = await client.get(
            "/api/v1/cases?limit=200",
            headers=headers,
        )
        assert response.status_code == 422

        # Limit too low
        response = await client.get(
            "/api/v1/cases?limit=0",
            headers=headers,
        )
        assert response.status_code == 422


# ============================================================
# PATCH /api/v1/cases/{case_id} Tests
# ============================================================


class TestUpdateCase:
    """Tests for PUT /api/v1/cases/{case_id} endpoint (v2.0 uses PUT not PATCH)."""

    async def test_update_case_success(
        self, client, mock_case_service, mock_case, headers
    ):
        """Test successful case update - v2.0 uses PUT and returns state response."""
        mock_case.title = "Updated Title"
        mock_case_service.get_case.return_value = mock_case
        mock_case_service.update_case.return_value = mock_case

        response = await client.put(
            "/api/v1/cases/case_123abc",
            json={"title": "Updated Title"},
            headers=headers,
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        # v2.0 API returns state response, not full case object
        assert data["success"] is True
        assert data["case_id"] == "case_123abc"
        assert "updated successfully" in data["message"].lower()

    async def test_a_state_beside_a_title_is_refused(
        self, client, mock_case_service, mock_case, headers
    ):
        """``state`` is not an update field (#2823): the whole body is refused
        with 422 before the route runs, and the title is not applied."""
        mock_case_service.get_case.return_value = mock_case

        response = await client.put(
            "/api/v1/cases/case_123abc",
            json={"title": "Updated", "state": "investigating"},
            headers=headers,
        )

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        mock_case_service.require_case.assert_not_awaited()
        mock_case_service.update_case.assert_not_awaited()

    async def test_update_case_not_found(self, client, mock_case_service, headers):
        """Test updating non-existent case - v2.0 uses PUT method."""
        from faultmaven.exceptions import NotFoundError

        mock_case_service.get_case.return_value = None
        mock_case_service.update_case.side_effect = NotFoundError("Case", "nonexistent")

        response = await client.put(
            "/api/v1/cases/nonexistent",
            json={"title": "Updated"},
            headers=headers,
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    async def test_update_case_forbidden(
        self, client, mock_case_service, mock_case, headers
    ):
        """The service's own refusal after the route's gate admitted the
        caller is a 403 - v2.0 uses PUT method."""
        from faultmaven.exceptions import AuthorizationError

        mock_case_service.get_case.return_value = mock_case
        mock_case_service.update_case.side_effect = AuthorizationError(
            "Case not accessible by enterprise"
        )

        response = await client.put(
            "/api/v1/cases/case_123abc",
            json={"title": "Updated"},
            headers=headers,
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN

    async def test_update_case_empty_request(
        self, client, mock_case_service, mock_case, headers
    ):
        """Test update with empty request body - v2.0 rejects empty updates."""
        mock_case_service.get_case.return_value = mock_case

        response = await client.put(
            "/api/v1/cases/case_123abc",
            json={},
            headers=headers,
        )

        # v2.0 API rejects empty updates with 400 Bad Request
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert "detail" in data
        assert (
            "no updates" in data["detail"].lower() or "update" in data["detail"].lower()
        )


# ============================================================
# DELETE /api/v1/cases/{case_id} Tests
# ============================================================


class TestDeleteCase:
    """Tests for DELETE /api/v1/cases/{case_id} endpoint."""

    async def test_delete_case_success(self, client, mock_case_service, headers):
        """Test successful case deletion."""
        mock_case_service.hard_delete_case.return_value = "deleted"

        response = await client.delete(
            "/api/v1/cases/case_123abc",
            headers=headers,
        )

        assert response.status_code == status.HTTP_204_NO_CONTENT

    async def test_delete_case_not_found(self, client, mock_case_service, headers):
        """Test deleting non-existent case - v2.0 DELETE is idempotent."""
        from faultmaven.exceptions import NotFoundError

        mock_case_service.hard_delete_case.side_effect = NotFoundError(
            "Case", "nonexistent"
        )

        response = await client.delete(
            "/api/v1/cases/nonexistent",
            headers=headers,
        )

        # v2.0: DELETE is idempotent - returns 204 even if case doesn't exist
        # REST principle: DELETE succeeds whether or not resource exists
        assert response.status_code == status.HTTP_204_NO_CONTENT

    async def test_delete_case_forbidden(self, client, mock_case_service, headers):
        """Test deleting a case from another enterprise - still returns 403."""
        from faultmaven.exceptions import AuthorizationError

        mock_case_service.hard_delete_case.side_effect = AuthorizationError(
            "Not authorized"
        )

        response = await client.delete(
            "/api/v1/cases/case_123abc",
            headers=headers,
        )

        # Authorization errors are NOT treated as idempotent success
        assert response.status_code == status.HTTP_403_FORBIDDEN

        """Test statistics for non-existent case."""
        mock_case_service.get_case.return_value = None

        response = await client.get(
            "/api/v1/cases/nonexistent/statistics",
            headers=headers,
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND


# ============================================================
# Error Handling Tests
# ============================================================


class TestErrorHandling:
    """Tests for error handling in case endpoints."""

    async def test_service_error_returns_500(self, client, mock_case_service, headers):
        """Test that service errors return 500."""
        from faultmaven.exceptions import ServiceError

        mock_case_service.create_case.side_effect = ServiceError("Database error")

        response = await client.post(
            "/api/v1/cases",
            json={
                "title": "Test",
                "description": "Test",
                "severity": "medium",
            },
            headers=headers,
        )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR

    async def test_validation_error_returns_400(
        self, client, mock_case_service, headers
    ):
        """Test that validation errors return 400."""
        from faultmaven.exceptions import ValidationException

        mock_case_service.create_case.side_effect = ValidationException(
            "title: Title is required"
        )

        response = await client.post(
            "/api/v1/cases",
            json={
                "title": "Test",
                "description": "Test",
                "severity": "medium",
            },
            headers=headers,
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST


# ============================================================
# POST /api/v1/cases/{case_id}/close Tests
# ============================================================


class TestCloseCase:
    """Tests for POST /api/v1/cases/{case_id}/close endpoint.

    #915: the previous route set ``case.state = CLOSED`` directly (rejected
    by the terminal-state validator → 500) and then called
    ``update_case_status``, which no real service implements — both masked
    here by an unspec'd AsyncMock. The route now delegates to
    ``ICaseService.close_case`` (engine executor: derived closure_reason,
    closed_at, action history) and maps its typed exceptions via the global
    handlers.
    """

    async def test_close_case_succeeds(
        self, app, client, mock_case_service, mock_user, headers
    ):
        """A closeable case returns 200 with the closure payload."""
        from faultmaven.api.v1.dependencies import get_case_repository

        closed_case = MagicMock()
        closed_case.closed_at = datetime.now(timezone.utc)
        closed_case.closure_reason = "inquiry_only"
        mock_case_service.close_case = AsyncMock(return_value=closed_case)
        # close_case archives reports via the repository; None skips that branch.
        app.dependency_overrides[get_case_repository] = lambda: None

        response = await client.post(
            "/api/v1/cases/case_123abc/close", json={}, headers=headers
        )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["case_id"] == "case_123abc"
        assert body["closed_at"]
        assert body["archived_reports"] == []
        mock_case_service.close_case.assert_awaited_once_with(
            "case_123abc", mock_user.user_id
        )

    async def test_close_already_terminal_returns_409(
        self, app, client, mock_case_service, headers
    ):
        """Closing an already-terminal case conflicts (409 via handler),
        labelled ``CASE_TERMINAL`` (#1907)."""
        from faultmaven.api.v1.dependencies import get_case_repository
        from faultmaven.exceptions import CASE_TERMINAL, ConflictError

        mock_case_service.close_case = AsyncMock(
            side_effect=ConflictError(
                "Case case_123abc is already closed",
                resource_type="Case",
                resource_id="case_123abc",
                conflict_reason="already_closed",
                error_code=CASE_TERMINAL,
            )
        )
        app.dependency_overrides[get_case_repository] = lambda: None

        response = await client.post(
            "/api/v1/cases/case_123abc/close", json={}, headers=headers
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert "already closed" in response.json()["detail"].lower()
        assert response.headers["x-error-code"] == CASE_TERMINAL

    async def test_close_unknown_or_unowned_returns_404(
        self, app, client, mock_case_service, headers
    ):
        """Unknown case — or a non-owner caller — is a 404 (not-403 posture)."""
        from faultmaven.api.v1.dependencies import get_case_repository
        from faultmaven.exceptions import NotFoundError

        mock_case_service.close_case = AsyncMock(
            side_effect=NotFoundError("Case", "case_123abc")
        )
        app.dependency_overrides[get_case_repository] = lambda: None

        response = await client.post(
            "/api/v1/cases/case_123abc/close", json={}, headers=headers
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND


# ============================================================
# GET /api/v1/cases/health Tests
# ============================================================


class TestGetCaseUITerminalVerification:
    """GET /api/v1/cases/{case_id}/ui on a terminal case carries where its
    problem statement stood (#1874, contract 11.3.0): through the route's
    response model and the discriminated union, not just the adapter."""

    @staticmethod
    def _investigating_case(statement: str) -> Case:
        from faultmaven.core.investigation.problem_status import (
            record_confirmed_statement,
        )
        from faultmaven.modules.case.contracts import (
            InquiryData,
            ProblemVerification,
        )

        case = Case(
            case_id="case_0000000000cc",
            user_id="user_789",
            enterprise_id="ent_456",
            title="Checkout alert",
            description=statement,
            state=CaseState.INVESTIGATING,
            inquiry=InquiryData(
                proposed_problem_statement=statement,
                problem_statement_confirmed=True,
                problem_statement_confirmed_at=datetime.now(timezone.utc),
            ),
            problem_verification=ProblemVerification(
                symptom_statement=statement, severity=CaseSeverity.HIGH
            ),
        )
        record_confirmed_statement(case)
        return case

    async def test_a_closed_false_alarm_serves_its_finding(
        self, client, mock_case_service, headers
    ):
        from faultmaven.core.investigation.problem_status import invalidate_problem
        from faultmaven.core.investigation.terminal_transitions import (
            execute_user_closure,
        )

        case = self._investigating_case("The checkout database is slow")
        invalidate_problem(case, evidence_ids=[], basis="latency stayed under 20ms")
        execute_user_closure(case, "user_789")
        mock_case_service.get_case.return_value = case

        response = await client.get(
            "/api/v1/cases/case_0000000000cc/ui", headers=headers
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["state"] == "closed"
        assert data["problem_statement"] == "The checkout database is slow"
        assert data["problem_verification"]["problem_status"] == "invalidated"
        assert (
            data["problem_verification"]["invalidation_finding"]
            == "latency stayed under 20ms"
        )

    async def test_a_case_closed_from_inquiry_serves_none(
        self, client, mock_case_service, headers
    ):
        from faultmaven.core.investigation.terminal_transitions import (
            execute_user_closure,
        )

        case = Case(
            case_id="case_0000000000cc",
            user_id="user_789",
            enterprise_id="ent_456",
            title="Maybe slow",
            description="maybe the checkout database is slow",
        )
        execute_user_closure(case, "user_789")
        mock_case_service.get_case.return_value = case

        response = await client.get(
            "/api/v1/cases/case_0000000000cc/ui", headers=headers
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["problem_verification"] is None


class TestCaseHealth:
    """Tests for GET /api/v1/cases/health endpoint."""

    async def test_get_case_health_success(self, client):
        """Test case health endpoint returns 200 and is healthy."""
        response = await client.get("/api/v1/cases/health")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["service"] == "case_management"
        assert data["status"] == "healthy"
        assert "timestamp" in data
        assert data["features"]["case_persistence"] is True

    async def test_get_case_health_unauthenticated(self, app):
        """Test case health endpoint is public and does not require JWT authentication."""
        from faultmaven.api.v1.auth_dependencies import require_authentication

        # Temporarily remove auth override to simulate unauthenticated request
        auth_override = app.dependency_overrides.pop(require_authentication, None)
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as unauth_client:
                response = await unauth_client.get("/api/v1/cases/health")
        finally:
            if auth_override is not None:
                app.dependency_overrides[require_authentication] = auth_override

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["status"] == "healthy"

    async def test_get_case_health_without_a_case_service_is_503(self, app, client):
        """No case service composed is not healthy (#2358)."""
        from faultmaven.modules.case.api.routes.dependencies import (
            _di_get_case_service_dependency,
        )

        async def _no_case_service():
            return None

        app.dependency_overrides[_di_get_case_service_dependency] = _no_case_service

        response = await client.get("/api/v1/cases/health")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json()["detail"] == "Case service unavailable"


# ============================================================
# Case Team-Sharing Endpoints (ADR-013 §D4)
# ============================================================


class TestCaseTeamShareEndpoints:
    """POST/DELETE /api/v1/cases/{case_id}/team-shares.

    Regression coverage for the auth wiring: require_authentication yields a
    user object (not a tuple), so the handler must read current_user.user_id.
    These drive the actual routes end-to-end (the service layer is mocked).
    """

    async def test_share_with_team_success(self, client, mock_case_service, headers):
        mock_case_service.share_case_with_team = AsyncMock(return_value=None)

        response = await client.post(
            "/api/v1/cases/case_123abc/team-shares",
            json={"team_id": "team_a"},
            headers=headers,
        )

        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["case_id"] == "case_123abc"
        assert data["team_id"] == "team_a"
        # The authenticated user's id (from current_user.user_id) is forwarded.
        mock_case_service.share_case_with_team.assert_awaited_once_with(
            "case_123abc", "team_a", "user_789"
        )

    async def test_share_with_team_forbidden(self, client, mock_case_service, headers):
        from faultmaven.exceptions import ValidationException

        mock_case_service.share_case_with_team = AsyncMock(
            side_effect=ValidationException("Only the case owner can share it")
        )

        response = await client.post(
            "/api/v1/cases/case_123abc/team-shares",
            json={"team_id": "team_a"},
            headers=headers,
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN

    async def test_unshare_from_team_success(self, client, mock_case_service, headers):
        mock_case_service.unshare_case_from_team = AsyncMock(return_value=True)

        response = await client.delete(
            "/api/v1/cases/case_123abc/team-shares/team_a", headers=headers
        )

        assert response.status_code == status.HTTP_204_NO_CONTENT
        mock_case_service.unshare_case_from_team.assert_awaited_once_with(
            "case_123abc", "team_a", "user_789"
        )

    async def test_unshare_from_team_not_shared_returns_404(
        self, client, mock_case_service, headers
    ):
        mock_case_service.unshare_case_from_team = AsyncMock(return_value=False)

        response = await client.delete(
            "/api/v1/cases/case_123abc/team-shares/team_a", headers=headers
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND
