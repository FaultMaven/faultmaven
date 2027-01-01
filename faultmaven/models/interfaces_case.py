"""Case management interfaces.

This module defines the interface contracts for case persistence and management,
following FaultMaven's interface-based dependency injection pattern.
"""

from abc import ABC, abstractmethod
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from faultmaven.modules.case.domain.models.case import Case
from faultmaven.modules.case.domain.models.deletion import CaseDeleteOutcome
from faultmaven.modules.case.domain.models.lifecycle import ParticipantRole
from faultmaven.modules.case.domain.owned_models.turn_receipt import TurnReceipt

from .api import CaseMessagesResponse
from .api_models import (
    CaseListFilter,
    CaseMessage,
    CaseParticipant,
    CaseRecord,
    CaseSearchRequest,
    CaseSummary,
)


class ICaseStore(ABC):
    """Interface for case data persistence operations.

    This interface defines the contract for storing and retrieving case data,
    typically implemented using Redis or another persistent store.
    """

    @abstractmethod
    async def create_case(self, case: Case) -> bool:
        """Create a new case in the store.

        Args:
            case: Case object to create

        Returns:
            True if case was created successfully
        """
        pass

    @abstractmethod
    async def get_case(self, case_id: str) -> Optional[Case]:
        """Retrieve a case by ID.

        Args:
            case_id: Unique case identifier

        Returns:
            Case object if found, None otherwise
        """
        pass

    @abstractmethod
    async def update_case(self, case_id: str, updates: Dict[str, Any]) -> bool:
        """Update case data.

        Args:
            case_id: Case identifier
            updates: Dictionary of fields to update

        Returns:
            True if update was successful
        """
        pass

    @abstractmethod
    async def delete_case(self, case_id: str) -> bool:
        """Delete a case from the store.

        Args:
            case_id: Case identifier

        Returns:
            True if case was deleted successfully
        """
        pass

    @abstractmethod
    async def list_cases(
        self, filters: Optional[CaseListFilter] = None
    ) -> List[CaseSummary]:
        """List cases with optional filtering.

        Args:
            filters: Optional filter criteria

        Returns:
            List of case summaries matching criteria
        """
        pass

    @abstractmethod
    async def search_cases(
        self, search_request: CaseSearchRequest
    ) -> List[CaseSummary]:
        """Search cases by content.

        Args:
            search_request: Search criteria and filters

        Returns:
            List of matching case summaries
        """
        pass

    @abstractmethod
    async def add_message_to_case(self, case_id: str, message: CaseMessage) -> bool:
        """Add a message to a case.

        Args:
            case_id: Case identifier
            message: Message to add

        Returns:
            True if message was added successfully
        """
        pass

    @abstractmethod
    async def get_case_messages(
        self, case_id: str, limit: int = 50, offset: int = 0
    ) -> List[CaseMessage]:
        """Get messages for a case.

        Args:
            case_id: Case identifier
            limit: Maximum number of messages to return
            offset: Offset for pagination

        Returns:
            List of case messages
        """
        pass

    @abstractmethod
    async def get_case_messages_enhanced(
        self,
        case_id: str,
        limit: int = 50,
        offset: int = 0,
        include_debug: bool = False,
    ) -> CaseMessagesResponse:
        """A page of the case's messages, with debug information on request.

        A stored row that cannot be loaded or converted is skipped and
        counted (``MESSAGE_PARSE_FAILED``); ``retrieved_count`` is the rows
        returned, and ``has_more`` / ``next_offset`` count the rows the page
        consumed.

        Args:
            case_id: Case identifier
            limit: Maximum number of messages to return
            offset: Offset for pagination
            include_debug: Whether to include debug information

        Returns:
            Enhanced response with messages and metadata

        Raises:
            NotFoundError: the case is missing (deleted after the caller's
                access check). Any other failure of the read propagates as
                itself, never answered as an empty page.
        """
        pass

    @abstractmethod
    async def get_user_cases(
        self, user_id: str, filters: Optional[CaseListFilter] = None
    ) -> List[CaseSummary]:
        """Get cases for a specific user.

        Args:
            user_id: User identifier
            filters: Optional additional filters

        Returns:
            List of user's cases
        """
        pass

    @abstractmethod
    async def add_case_participant(
        self,
        case_id: str,
        user_id: str,
        role: ParticipantRole,
        added_by: Optional[str] = None,
    ) -> bool:
        """Add a participant to a case.

        Args:
            case_id: Case identifier
            user_id: User to add
            role: Role to assign
            added_by: User who added the participant

        Returns:
            True if participant was added successfully
        """
        pass

    @abstractmethod
    async def remove_case_participant(self, case_id: str, user_id: str) -> bool:
        """Remove a participant from a case.

        Args:
            case_id: Case identifier
            user_id: User to remove

        Returns:
            True if participant was removed successfully
        """
        pass

    @abstractmethod
    async def update_case_activity(
        self, case_id: str, session_id: Optional[str] = None
    ) -> bool:
        """Update case last activity timestamp.

        Args:
            case_id: Case identifier
            session_id: Optional session ID that triggered the activity

        Returns:
            True if activity was updated successfully
        """
        pass

    @abstractmethod
    async def get_case_analytics(self, case_id: str) -> Dict[str, Any]:
        """Get analytics data for a case.

        Args:
            case_id: Case identifier

        Returns:
            Dictionary containing case analytics
        """
        pass


class ICaseService(ABC):
    """Interface for case business logic and orchestration.

    This interface defines the contract for case management business operations,
    coordinating between case storage, session management, and other services.
    """

    @abstractmethod
    async def create_case(
        self,
        title: str,
        description: Optional[str] = None,
        owner_id: Optional[str] = None,
        session_id: Optional[str] = None,
        initial_message: Optional[str] = None,
    ) -> Case:
        """Create a new troubleshooting case.

        Args:
            title: Case title
            description: Optional case description
            owner_id: Optional owner user ID
            session_id: Optional session to associate with case
            initial_message: Optional initial message content

        Returns:
            Created case object
        """
        pass

    @abstractmethod
    async def get_case(
        self,
        case_id: str,
        user_id: Optional[str] = None,
        *,
        driver_only: bool = False,
        creator_only: bool = False,
    ) -> Optional[Case]:
        """Get a case with optional access control.

        Args:
            case_id: Case identifier
            user_id: Optional user ID for access control
            driver_only: Admit only the case's effective driver (ADR-020 D2)
            creator_only: Admit only the creator (ADR-020 D2)

        Returns:
            The case, or ``None`` exactly when it does not exist or the caller
            may not access it. A failure to read the case or to decide access
            raises (#2996).
        """
        pass

    @abstractmethod
    async def require_case(
        self,
        case_id: str,
        user_id: Optional[str],
        *,
        driver_only: bool = False,
        creator_only: bool = False,
    ) -> Case:
        """The case, or the refusal every case route answers (#2806).

        Raises:
            NotFoundError: ``("Case", case_id)`` — the caller cannot read it
                (absent, deleted, or outside their read scope; not told
                apart). Answered 404 ``x-error-code: CASE_NOT_FOUND``.
            CaseNotDriverError: ``driver_only`` and the caller reads the case
                but does not drive it. Answered 403 ``CASE_NOT_DRIVER``.
            AuthorizationError: ``creator_only`` and the caller reads the
                case but did not create it.
            Anything the repository raises, untouched (a 5xx, never a 404).
        """
        pass

    @abstractmethod
    async def read_record(self, case_id: str, user_id: str) -> CaseRecord:
        """The record of an archived case, for a caller who may read the case.

        Raises:
            NotFoundError: as :meth:`require_case`, before anything else is read.
            CaseRecordError: there is none to give; ``error_code`` says why.
        """
        pass

    @abstractmethod
    async def get_turn_receipt(
        self,
        *,
        enterprise_id: str,
        case_id: str,
        author_id: str,
        idempotency_key: str,
    ) -> Optional[TurnReceipt]:
        """The receipt a committed keyed turn left, or ``None`` (#1888).

        ``author_id`` is the caller: a principal reads back only its own
        receipts, so the lookup needs no access check of its own.
        """
        pass

    @abstractmethod
    async def update_case(
        self, case_id: str, updates: Dict[str, Any], user_id: Optional[str] = None
    ) -> bool:
        """Update a case's title or description, with access control.

        Args:
            case_id: Case identifier
            updates: ``title`` and/or ``description``; any other key raises
                ``ValidationException`` before anything is written (#2823)
            user_id: Optional user ID for access control

        Returns:
            True if update was successful

        Raises:
            ValidationException: a key other than ``title`` or ``description``.
            NotFoundError: the caller cannot read the case, or it was deleted.
            CaseNotDriverError: the caller reads it but does not drive it, at
                the gate or on a fresh load of the write.
            ConflictError: ``CASE_TERMINAL``, a description edit on a resolved
                or closed case; ``CASE_VERSION_CONFLICT``, a lost version race.
        """
        pass

    @abstractmethod
    async def close_case(self, case_id: str, user_id: str) -> Case:
        """Close a case (user-initiated terminal transition, driver-only).

        Implementations must route through the engine's closure executor
        (derived closure_reason, closed_at, action history) — never mutate
        ``case.state`` directly (#915).

        Args:
            case_id: Case identifier
            user_id: Caller — must be the case's effective driver (ADR-020 D2)

        Returns:
            The closed Case

        Raises:
            NotFoundError: The caller cannot read the case (#2806)
            CaseNotDriverError: The caller reads it but does not drive it
            ConflictError: ``CASE_TERMINAL``, the case is already resolved or
                closed; ``CASE_VERSION_CONFLICT``, a lost version race
        """
        pass

    @abstractmethod
    async def reassign_driver(
        self, case_id: str, actor_user_id: str, target_user_id: str
    ) -> Case:
        """Hand the case's driving to ``target_user_id`` (ADR-020 D4).

        The caller must be the creator or the effective driver; the target
        must be one of :meth:`list_driver_candidates`. Versioned: bumps
        ``cases.version`` and writes a ``case_driver_changed`` audit row.

        Raises:
            NotFoundError: the case is absent or the caller cannot read it.
            AuthorizationError: a reader who is neither creator nor driver.
            ValidationException: the target is not a candidate.
            ConflictError: a lost version race (``CASE_VERSION_CONFLICT``).
                A terminal case is not refused.
        """
        pass

    @abstractmethod
    async def set_runbook_use(
        self,
        case_id: str,
        user_id: str,
        *,
        use_runbooks: bool,
        use_builtin_runbooks: bool,
    ) -> None:
        """Which runbooks the case's investigation may search, from its next
        turn on. The driver's write, on an open case; bumps no version.

        Raises:
            NotFoundError: the case is absent or the caller cannot read it.
            CaseNotDriverError: a reader who does not drive it.
            ConflictError: ``CASE_TERMINAL``, or the case is being deleted or
                archived (``CaseMarkedError``).
        """
        pass

    @abstractmethod
    async def list_driver_candidates(self, case_id: str, actor_user_id: str) -> list:
        """Who the case's driver may be handed to: the creator, then the active
        individual members of the teams it is shared with (ADR-020 D4). Same
        refusals as :meth:`reassign_driver`'s caller check."""
        pass

    @abstractmethod
    async def get_or_create_case_for_session(
        self,
        session_id: str,
        user_id: Optional[str] = None,
        force_new: bool = False,
        title: Optional[str] = None,
    ) -> str:
        """Get existing case for session or create new one.

        Args:
            session_id: Session identifier
            user_id: Optional user identifier
            force_new: Force creation of new case
            title: Optional case title (default: auto-generated)

        Returns:
            Case ID
        """
        pass

    @abstractmethod
    async def link_session_to_case(
        self, session_id: str, case_id: str, user_id: Optional[str]
    ) -> bool:
        """Link a session to an existing case.

        Args:
            session_id: Session identifier
            case_id: Case identifier
            user_id: The caller, who must be the case's effective DRIVER: the
                link is an investigation write (ADR-020 D2). REQUIRED — a gate whose enforcement
                depends on a caller remembering a keyword is the omission this
                member is being fixed for (#1393/#1398). ``None`` means an
                internal caller with no user, passed deliberately rather than
                by forgetting.

        Returns:
            True if the link was made and persisted

        Raises:
            NotFoundError: the case does not exist, or the caller does not drive
                it. Distinct from returning False, which means the link itself
                failed — a 404 and a 500 respectively.
        """
        pass

    @abstractmethod
    async def get_case_conversation_context(self, case_id: str, limit: int = 10) -> str:
        """Get formatted conversation context for LLM.

        Args:
            case_id: Case identifier
            limit: Maximum number of messages to include

        Returns:
            Formatted conversation context string
        """
        pass

    @abstractmethod
    async def resume_case_in_session(
        self, case_id: str, session_id: str, user_id: Optional[str]
    ) -> bool:
        """Resume an existing case in a new session.

        Args:
            case_id: Case identifier
            session_id: Session identifier
            user_id: The caller, forwarded to ``link_session_to_case``'s gate.

        Returns:
            True if the case was resumed

        Raises:
            NotFoundError: the case does not exist or the caller does not own it
        """
        pass

    @abstractmethod
    async def hard_delete_case(
        self, case_id: str, user_id: Optional[str] = None
    ) -> CaseDeleteOutcome:
        """Permanently delete a case and every store's data for it, or fail
        and keep the case (#1016). Every store is cleared before the row;
        a store that cannot be cleared raises and the row stays. Once the case
        is marked as being deleted (#3566) a failure returns ``will_finish``.

        Args:
            case_id: Case identifier
            user_id: Optional user ID for access control

        Returns:
            ``deleted``; ``will_finish`` when the case is marked and the delete
            is not confirmed: the case is gone already, or the finisher
            deletes it; ``not_creator`` when ``user_id`` sees the
            case but did not create it.

        Raises:
            NotFoundError: no such case, or ``user_id`` cannot see it.
        """
        pass

    @abstractmethod
    async def delete_in_progress(self, case_id: str, enterprise_id: str) -> bool:
        """Whether a delete of the case runs: its tombstone stands (#2510).

        Best-effort: ``False`` means no delete is known to run (no store, a
        failed read, or a tombstone that lapsed under a slow delete). Never
        raises, and checks no access: the caller has read the case.
        """
        pass

    @abstractmethod
    async def list_user_cases(
        self, user_id: str, filters: Optional[CaseListFilter] = None
    ) -> Tuple[List[CaseSummary], int]:
        """List cases for a user (paginated).

        Pagination (``limit``/``offset``) and ``include_empty`` from
        ``filters`` are applied in the repository query, so the returned page
        and the total count stay consistent.

        Args:
            user_id: User identifier
            filters: Optional filter criteria (state, source, limit, offset,
                include_empty, team_id, created_after, created_before)

        Returns:
            Tuple of (case summaries for the requested page, total match count).
            The total is the full number of matches, NOT the page length — the
            API layer uses it to compute ``has_more``.
        """
        pass

    @abstractmethod
    async def list_all_cases(
        self, filters: Optional[CaseListFilter] = None
    ) -> Tuple[List[CaseSummary], int]:
        """List cases across ALL users (platform-admin read, single-tenant).

        Unlike ``list_user_cases``, this is NOT scoped by ``user_id``. It backs
        the platform-admin case view (ADR-012 D9) under
        ``TENANT_PROVIDER=single``; under ``multi`` the API layer reads the
        cross-enterprise metadata instead, because row-level security would
        narrow this read to one enterprise. Authorization
        (``require_platform_admin``) and the D9 metadata/content projection are
        enforced at the API layer — this method must only be reached for a
        platform admin, and always returns full summaries.

        Args:
            filters: Optional filter criteria (state, limit, offset, include_empty)

        Returns:
            Tuple of (case summaries for the requested page, total match count)
        """
        pass

    @abstractmethod
    async def search_cases(
        self, search_request: CaseSearchRequest, user_id: Optional[str] = None
    ) -> List[CaseSummary]:
        """Search cases with access control.

        Args:
            search_request: Search criteria
            user_id: Optional user ID for access control

        Returns:
            List of matching cases
        """
        pass

    @abstractmethod
    async def get_case_analytics(self, case_id: str) -> Dict[str, Any]:
        """Get case analytics and metrics.

        Args:
            case_id: Case identifier

        Returns:
            Case analytics dictionary
        """
        pass

    @abstractmethod
    async def get_case_messages_enhanced(
        self,
        case_id: str,
        limit: int = 50,
        offset: int = 0,
        include_debug: bool = False,
    ) -> CaseMessagesResponse:
        """A page of the case's messages, with debug information on request.

        A stored row that cannot be loaded or converted is skipped and
        counted (``MESSAGE_PARSE_FAILED``); ``retrieved_count`` is the rows
        returned, and ``has_more`` / ``next_offset`` count the rows the page
        consumed.

        Args:
            case_id: Case identifier
            limit: Maximum number of messages to return
            offset: Offset for pagination
            include_debug: Whether to include debug information

        Returns:
            CaseMessagesResponse with messages and metadata

        Raises:
            NotFoundError: the case is missing (deleted after the caller's
                access check). Any other failure of the read propagates as
                itself, never answered as an empty page.
        """
        pass


class ICaseNotificationService(ABC):
    """Interface for case-related notifications.

    This interface defines the contract for sending notifications about
    case events like sharing, updates, and status changes.
    """

    @abstractmethod
    async def notify_case_shared(
        self,
        case_id: str,
        target_user_id: str,
        sharer_user_id: str,
        role: ParticipantRole,
    ) -> bool:
        """Notify user about case being shared with them.

        Args:
            case_id: Case identifier
            target_user_id: User receiving the share
            sharer_user_id: User who shared the case
            role: Role assigned to the user

        Returns:
            True if notification was sent successfully
        """
        pass

    @abstractmethod
    async def notify_case_updated(
        self, case_id: str, update_type: str, updated_by: Optional[str] = None
    ) -> bool:
        """Notify participants about case updates.

        Args:
            case_id: Case identifier
            update_type: Type of update performed
            updated_by: User who made the update

        Returns:
            True if notifications were sent successfully
        """
        pass

    @abstractmethod
    async def notify_case_message(self, case_id: str, message: CaseMessage) -> bool:
        """Notify participants about new case messages.

        Args:
            case_id: Case identifier
            message: New message added

        Returns:
            True if notifications were sent successfully
        """
        pass


class ICaseIntegrationService(ABC):
    """Interface for integrating cases with external systems.

    This interface defines the contract for integrating case data with
    external ticketing systems, knowledge bases, and other tools.
    """

    @abstractmethod
    async def export_case(self, case_id: str, format_type: str) -> Dict[str, Any]:
        """Export case data in specified format.

        Args:
            case_id: Case identifier
            format_type: Export format (json, pdf, markdown, etc.)

        Returns:
            Exported case data
        """
        pass

    @abstractmethod
    async def sync_to_knowledge_base(self, case_id: str) -> bool:
        """Sync resolved case to knowledge base.

        Args:
            case_id: Case identifier

        Returns:
            True if sync was successful
        """
        pass

    @abstractmethod
    async def create_external_ticket(
        self, case_id: str, system: str, ticket_data: Dict[str, Any]
    ) -> Optional[str]:
        """Create ticket in external system.

        Args:
            case_id: Case identifier
            system: External system identifier
            ticket_data: Ticket creation data

        Returns:
            External ticket ID if successful, None otherwise
        """
        pass
