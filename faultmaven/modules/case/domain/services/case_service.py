"""Case Service Module

Purpose: Core case management service for troubleshooting persistence

This service provides business logic for managing troubleshooting cases that
persist across multiple sessions, enabling conversation continuity and
collaborative troubleshooting.

Core Responsibilities:
- Case lifecycle management (create, update, archive)
- Case-session association and linking
- Conversation context management
- Case sharing and collaboration
- Access control and permissions
- Case analytics and metrics
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)
from uuid import uuid4

from pydantic import ValidationError

from faultmaven.config.tenant_context import (
    get_current_billing_organization_id,
    get_current_enterprise_id,
    get_current_tenant_id,
)
from faultmaven.exceptions import (
    CASE_RECORD_NOT_FOUND,
    CASE_RECORD_UNAVAILABLE,
    CASE_TERMINAL,
    CASE_VERSION_CONFLICT,
    AuthorizationError,
    CaseBeingDeletedError,
    CaseNotDriverError,
    CaseRecordError,
    ConflictError,
    NotFoundError,
    ServiceException,
    ValidationException,
)
from faultmaven.infrastructure.concurrency.inflight import (
    CaseDeleteGate,
    CaseDeleteUnavailable,
    CaseWorkInProgress,
)
from faultmaven.infrastructure.deletion_records.base import (
    BeforeStart,
    DeletionRecord,
    DeletionRecordsError,
    FinishOutcome,
    IDeletionRecords,
    Subject,
    write_record,
)
from faultmaven.infrastructure.observability.trace_erasure import (
    STORE_NAME as LLM_TRACES,
)
from faultmaven.infrastructure.observability.tracing import trace
from faultmaven.infrastructure.persistence.database import get_db_session
from faultmaven.models.api import Source
from faultmaven.models.api_models import (
    CaseAccess,
    CaseCreateRequest,
    CaseListFilter,
    CaseMessage,
    CaseParticipant,
    CaseRecord,
    CaseSearchRequest,
    CaseSummary,
    CaseUpdateRequest,
)
from faultmaven.models.interfaces import ISessionStore
from faultmaven.models.interfaces_case import ICaseService
from faultmaven.modules.auth.contracts import is_team_member
from faultmaven.modules.case.contracts import (
    MESSAGE_METADATA_KB_SOURCES,
    AnswerKind,
    AnswerVia,
    CaseDeleteOutcome,
    CaseDeletion,
    CaseRecordIds,
    ICaseAccountReader,
    ICaseStoreEraser,
    MessageRowKind,
    TurnReceipt,
    WritePoint,
    append_message_row,
    is_server_written_assistant_row,
    is_server_written_user_row,
)
from faultmaven.modules.case.domain.models.case import Case
from faultmaven.modules.case.domain.models.lifecycle import CaseState
from faultmaven.modules.case.domain.services.archiving_undo import ArchivingUndo
from faultmaven.modules.case.domain.services.case_archiving import (
    KEPT_BY_THE_TRIM,
    CaseArchiver,
)
from faultmaven.modules.case.domain.services.case_driver import CaseDriverMixin
from faultmaven.modules.case.domain.services.case_erasure import session_pointer_key
from faultmaven.modules.case.infrastructure.archiving.archive import (
    ArchiveReadError,
    ArchiveStorage,
    archive_that_counts,
    read_text,
)
from faultmaven.modules.case.infrastructure.case_repository import CaseRepository
from faultmaven.utils.datetime import parse_utc_timestamp
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.serialization import to_json_compatible

logger = logging.getLogger(__name__)


def _case_message_from(case: Case, row: Dict[str, Any]) -> CaseMessage:
    """Convert one stored message dict into a ``CaseMessage``.

    Takes the case as well as the row because labelling each row with its
    investigation turn needs ``turn_history`` (#1387), and the sole caller
    (``get_case_messages_enhanced``) must therefore load the case ONCE —
    reading it twice for the two halves of one answer is how the two come from
    different snapshots.

    One row, not a page: the caller converts each row of the page inside its
    per-row guard, so a stored row this refuses is skipped and counted rather
    than emptying the page (#2333).
    """
    # Per case-storage-design.md Section 4.7, use "created_at"
    return CaseMessage(
        message_id=row["message_id"],
        case_id=case.case_id,
        turn_number=row.get("turn_number", 0),
        role=row.get("role", "user"),
        content=row["content"],
        created_at=row.get("created_at"),
        author_id=row.get("author_id"),
        token_count=row.get("token_count"),
        metadata=row.get("metadata", {}),
        attachments=row.get("attachments"),
    )


def _published_sources(stored: Any, *, message_id: str) -> Optional[List[Source]]:
    """The row's stored KB sources as ``Source`` models, skipping any that fail.

    Validated one at a time OUTSIDE the message's own parse: a stored entry
    that no longer fits ``Source`` (a later schema change, a hand-repaired
    blob) loses that citation, never the answer it was attached to.
    """
    if not isinstance(stored, list):
        return None
    sources: List[Source] = []
    for entry in stored:
        try:
            sources.append(Source.model_validate(entry))
        except ValidationError:
            logger.warning(
                "Dropped an unreadable KB source from message %s", message_id
            )
    return sources or None


def _terminal_refusal(case_id: str, state: CaseState) -> ConflictError:
    """A write refused because the case is resolved or closed (#1907)."""
    return ConflictError(
        f"Case {case_id} is already {state.value}",
        resource_type="Case",
        resource_id=case_id,
        conflict_reason="already_closed",
        error_code=CASE_TERMINAL,
    )


def _version_conflict(case_id: str, doing: str) -> ConflictError:
    """A write that lost its version race on every attempt (#2825)."""
    return ConflictError(
        f"Case {case_id} changed while {doing}; reload and retry",
        resource_type="Case",
        resource_id=case_id,
        conflict_reason="concurrent_update",
        error_code=CASE_VERSION_CONFLICT,
    )


class CaseService(CaseDriverMixin, ICaseService):
    """Service for centralized case management and coordination"""

    def __init__(
        self,
        case_repository: CaseRepository,
        session_store: Optional[ISessionStore] = None,
        settings: Optional[Any] = None,
        max_cases_per_user: int = 100,
        team_service: Optional[Any] = None,
        share_repository: Optional[Any] = None,
        account_reader: Optional[ICaseAccountReader] = None,
        store_erasers: Sequence[ICaseStoreEraser] = (),
        stores_not_configured: Sequence[str] = (),
        delete_gate: Optional[CaseDeleteGate] = None,
        deletion_records: Optional[IDeletionRecords] = None,
        record_ids: Optional[CaseRecordIds] = None,
        archive_storage: Optional[ArchiveStorage] = None,
    ):
        """
        Initialize the Case Service

        Args:
            case_repository: Case repository for persistence (reports are handled via repository)
            session_store: Optional session store for integration
            settings: Configuration settings for the service
            max_cases_per_user: Maximum cases per user
            team_service: Optional team-membership resolver (``list_all_user_team_ids``).
                Unwired in standalone — the shared-case arm then resolves empty.
            share_repository: Optional ``IShareRepository`` for the case read
                allowlist (``owned ∪ shared-to-my-teams``, ADR-013 §D4). Both
                degrade gracefully to owner-only when absent.
            account_reader: The account store's ``get_many_in_enterprise``:
                display names for the case rows and the facts that make an
                account a driver candidate (ADR-020 D4/D5). Absent, names read
                null and only the creator is a candidate.
            store_erasers: One ``ICaseStoreEraser`` per store holding a case's
                data, run in this order before the row is deleted (#1016).
            stores_not_configured: Stores this deployment does not have, named
                as such in the ``case_deleted`` audit row.
            delete_gate: Where a delete writes its tombstone and reads the
                case's in-flight lease (#2096). The composition always wires
                one; ``None`` (a service a test builds) leaves deletes ungated.
            deletion_records: Where a delete writes its ``requested`` and
                ``completed``. The composition always wires it for the API;
                without it an unmarked case cannot be deleted.
            record_ids: The ids a ``requested`` holds. The composition always
                wires it; ``None`` (a service a test builds) records none.
            archive_storage: Where the archives of cases are. Without it no
                record can be read, and no case archived.
        """
        self.repository = case_repository
        self.session_store = session_store
        self.store_erasers = tuple(store_erasers)
        self.stores_not_configured = tuple(stores_not_configured)
        self.delete_gate = delete_gate
        self.deletion_records = deletion_records
        self.record_ids = record_ids
        self.archive_storage = archive_storage
        self._settings = settings
        self.team_service = team_service
        self.share_repository = share_repository
        self.account_reader = account_reader

        # Use settings values if available, otherwise use parameter defaults
        if settings and hasattr(settings, "case"):
            self.max_cases_per_user = getattr(
                settings.case, "max_per_user", max_cases_per_user
            )
        else:
            self.max_cases_per_user = max_cases_per_user
        #: What a new case starts with (``Case.runbook_use``) when its creator
        #: saved no preference.
        knowledge = getattr(settings, "knowledge", None)
        self.runbook_defaults = {
            "use_runbooks": getattr(knowledge, "investigation_runbooks_default", True),
            "use_builtin_runbooks": getattr(
                knowledge, "investigation_builtin_runbooks_default", False
            ),
        }

    @trace("case_service_create_case")
    async def create_case(
        self,
        title: Optional[str] = None,
        description: Optional[str] = None,
        owner_id: Optional[str] = None,
        session_id: Optional[str] = None,
        initial_message: Optional[str] = None,
        source: str = "copilot",
    ) -> Case:
        """
        Create a new troubleshooting case

        Args:
            title: Case title (required)
            owner_id: Required owner user ID
            description: Optional case description
            session_id: Optional session to associate with case
            initial_message: Optional initial message content (added as USER_QUERY message)

        Returns:
            Created case object

        Raises:
            ValidationException: If input validation fails
            ServiceException: If case creation fails
        """
        # Validate owner_id
        if not owner_id or not owner_id.strip():
            raise ValidationException("Owner ID is required")

        try:
            # Check user case limits and prepare for title auto-generation
            user_cases_list, total = await self.repository.list(
                user_id=owner_id.strip()
            )
            # Only count non-terminal cases
            active_cases = [
                c
                for c in user_cases_list
                if c.state not in [CaseState.RESOLVED, CaseState.CLOSED]
            ]

            if len(active_cases) >= self.max_cases_per_user:
                raise ValidationException(
                    f"User has reached maximum case limit ({self.max_cases_per_user})"
                )

            # Auto-generate title if not provided (Format: Case-YYMMDD-N)
            if not title or not title.strip():
                # Format: Case-YYMMDD-N (e.g., Case-260128-1)
                # Sequence counter resets daily via key expiration/change
                now = datetime.now(timezone.utc)
                date_str = now.strftime("%y%m%d")  # YYMMDD (Year-safe)

                # 1. Get Redis Counter (Atomic, High Performance)
                redis_seq = 0
                if self.session_store:
                    try:
                        # Key format: case_seq:{user_id}:{YYMMDD}
                        seq_key = f"case_seq:{owner_id.strip()}:{date_str}"
                        redis_seq = await self.session_store.increment_counter(
                            seq_key, ttl=172800
                        )
                    except Exception as e:
                        logger.warning(
                            f"Failed to increment atomic counter (Redis): {exception_log_name(e)}"
                        )

                # 2. Get Database Count (Persistence, Robustness)
                # Always check DB to ensure we don't duplicate if Redis was reset (e.g. restart)
                db_count = 0
                try:
                    db_count = await self.repository.count_user_cases_on_date(
                        owner_id.strip(), now.date()
                    )
                except Exception as e:
                    logger.error(
                        f"Failed to count cases in DB: {exception_log_name(e)}"
                    )

                # 3. Hybrid Strategy: Max of both
                # - If Redis is fresh (0) but DB has 5 cases, we start at 6.
                # - If Redis is ahead (10) but DB has 5 (lag), we use 10.
                sequence = max(redis_seq, db_count + 1)

                # Fallback safeguard
                if sequence == 0:
                    sequence = 1

                title = f"Case-{date_str}-{sequence}"
                logger.debug(f"Auto-generated title: {title}")
            else:
                title = title.strip()
                if len(title) > 200:
                    raise ValidationException("Case title cannot exceed 200 characters")

            # Two stamps, two meanings (ADR-017 D1/D2).
            #
            # ``enterprise_id`` is ISOLATION. The request->tenant middleware
            # (api/middleware/tenant_scope.py) binds it once per request: the
            # Standalone enterprise in single-tenant mode, or the caller's
            # verified ``enterprise_id`` claim in multi-tenant mode. It is the
            # same value RLS scopes every query to, so the write stamp and the
            # read-isolation boundary can never diverge.
            #
            # ``organization_id`` is BILLING, and is ``None`` whenever nobody
            # pays for this account — the ordinary answer in standalone and for
            # a cloud account in no organization. It decides nothing about
            # visibility, which is why it is read from a different binding.
            resolved_enterprise_id = get_current_enterprise_id()
            resolved_organization_id = get_current_billing_organization_id()

            creator = (
                await self._accounts(resolved_enterprise_id, [owner_id.strip()])
            ).get(owner_id.strip())
            runbook_use = dict(self.runbook_defaults)
            if creator is not None:
                for name in runbook_use:
                    saved = getattr(creator, name)
                    if saved is not None:
                        runbook_use[name] = saved

            # Create new case using milestone-based model
            case = Case(
                title=title,
                description=description.strip() if description else "",
                user_id=owner_id.strip(),
                enterprise_id=resolved_enterprise_id,
                organization_id=resolved_organization_id,
                source=source if source in ("copilot", "slack", "api") else "copilot",
                **runbook_use,
            )

            # The initial message, if there is one, is turn 1. A blank one —
            # ``None``, ``""`` or any whitespace spelling — writes NO row: the
            # row kind decides that (#1452), because blank content is refused
            # by the repository and, this being an AGGREGATE save, the refusal
            # would 500 case creation outright (#1443).
            append_message_row(
                case,
                MessageRowKind.INITIAL_MESSAGE,
                initial_message,
                turn_number=1,
                author_id=owner_id.strip(),
                metadata={},
            )
            case.message_count = len(case.messages)

            # Session association via session store if available
            if session_id and self.session_store:
                try:
                    await self.session_store.set(
                        session_pointer_key(session_id),
                        case.case_id,
                        ttl=86400,  # 24 hours
                    )
                except Exception as e:
                    logger.warning(
                        f"Failed to update session with case ID: {exception_log_name(e)}"
                    )

            # Save the case with its first outcome record: an INQUIRY case
            # holds nothing to mint, and its description is the statement in
            # force (#2811).
            from faultmaven.core.investigation.outcome import record_before_save

            record_before_save(case, at=WritePoint.CREATE)
            saved_case = await self.repository.save(case)

            # Share-creation defaults (ADR-013 §D3). A Slack-originated case is
            # auto-shared to the workspace's Team at creation, so every Team
            # member sees it (the "visible to the whole team via Slack" promise);
            # a Copilot case stays personal-until-shared (no share row). Inert in
            # standalone — see ``_auto_share_slack_case``.
            if saved_case.source == "slack":
                await self._auto_share_slack_case(saved_case)

            logger.info(
                f"Created case {saved_case.case_id} with title_len={len(title or '')}"
            )
            return saved_case

        except ValidationException:
            raise
        except Exception as e:
            logger.error(f"Failed to create case: {exception_log_name(e)}")
            raise ServiceException(f"Case creation failed: {str(e)}") from e

    @trace("case_service_get_turn_receipt")
    async def get_turn_receipt(
        self,
        *,
        enterprise_id: str,
        case_id: str,
        author_id: str,
        idempotency_key: str,
    ) -> Optional[TurnReceipt]:
        """The receipt a committed keyed turn left, or ``None`` (#1888).

        No access check, by construction rather than by omission: the receipt
        is keyed on ``author_id``, which the turn route passes as the
        authenticated caller, so nobody can read back a receipt that is not
        their own. The route asks only after its own case lookup.
        """
        return await self.repository.get_turn_receipt(
            enterprise_id=enterprise_id,
            case_id=case_id,
            author_id=author_id,
            idempotency_key=idempotency_key,
        )

    @trace("case_service_get_case")
    async def get_case(
        self,
        case_id: str,
        user_id: Optional[str] = None,
        *,
        driver_only: bool = False,
        creator_only: bool = False,
    ) -> Optional[Case]:
        """
        Get a case with optional access control

        Args:
            case_id: Case identifier
            user_id: Optional user ID for access control
            driver_only: Admit only the case's EFFECTIVE DRIVER (ADR-020 D2):
                the investigation writes — turns' companions, edits, title,
                resume and session writes, close, reports, case data. The
                driver must also still READ the case, so a driver who lost
                every share is refused here even before a release reached
                them.
            creator_only: Admit only the CREATOR (``cases.user_id``): the
                governance writes — delete, share, unshare (ADR-020 D2).

            Every read passes neither. They are exclusive; passing both is a
            programming error.

        Returns:
            The case, or ``None`` exactly when it does not exist or the caller
            may not access it. A failure to read the case, or to decide access
            (the caller's teams or the cases shared to them included), raises
            and never yields the case (#2996).
        """
        if not case_id or not case_id.strip():
            return None

        case = await self.repository.get(case_id)
        if not case:
            return None

        # Access control (ADR-020 D2, through the one resolver ``_may_access``):
        # a READ admits the creator ∪ shared-to-my-teams (ADR-013 §D4), the
        # single-case gate transitively guarding reports, exports, analytics and
        # messages. A WRITE narrows it to the effective driver (investigation)
        # or the creator (governance). Inside one enterprise nothing else stands
        # between two accounts — the tenant admits both rows — so these flags
        # are the whole of the write boundary.
        if not await self._may_access(
            case,
            user_id,
            driver_only=driver_only,
            creator_only=creator_only,
            strict=True,
        ):
            return None

        return case

    async def _may_access(
        self,
        case: Case,
        user_id: Optional[str],
        *,
        driver_only: bool = False,
        creator_only: bool = False,
        strict: bool = False,
    ) -> bool:
        """Whether ``user_id`` may reach ``case`` — THE resolver (ADR-020 D2).

        - read (no flag): creator ∪ shared-to-my-teams;
        - ``creator_only``: the creator;
        - ``driver_only``: the effective driver (``COALESCE(driver_id,
          user_id)``), who must ALSO pass the read rule. Driving grants no
          visibility (ADR-020 D1), so a driver who has lost every share is
          refused here even if no release has reached the row yet: security
          never depends on the release hooks (D3).

        A falsy ``user_id`` admits (an internal caller with no principal); every
        route passes the authenticated caller. :meth:`get_case` and
        :meth:`require_case` both decide through it.

        ``strict`` is for a single-case decision (both of those pass it): a
        failure resolving the shared-to-my-teams arm raises instead of
        collapsing it to owner-only (see :meth:`_resolve_shared_case_ids`).
        """
        if driver_only and creator_only:
            raise ValueError("driver_only and creator_only are exclusive")
        if not user_id:
            return True
        if creator_only:
            admitted = case.user_id == user_id
        elif driver_only:
            admitted = case.effective_driver_id == user_id and (
                case.user_id == user_id
                or case.case_id
                in await self._resolve_shared_case_ids(user_id, strict=strict)
            )
        else:
            admitted = (
                case.user_id == user_id
                or case.case_id
                in await self._resolve_shared_case_ids(user_id, strict=strict)
            )
        if not admitted:
            logger.warning(
                "User %s denied %s access to case %s (creator: %s, driver: %s)",
                user_id,
                "creator" if creator_only else "driver" if driver_only else "read",
                case.case_id,
                case.user_id,
                case.effective_driver_id,
            )
        return admitted

    async def require_case(
        self,
        case_id: str,
        user_id: Optional[str],
        *,
        driver_only: bool = False,
        creator_only: bool = False,
    ) -> Case:
        """The case, for a gate: raises where :meth:`get_case` answers ``None``.

        The one case lookup behind every case route's refusals (#2806):

        - the caller cannot READ the case (it does not exist, was deleted, or
          is outside creator ∪ shared-to-my-teams): ``NotFoundError("Case")``,
          answered 404 ``x-error-code: CASE_NOT_FOUND``. The same for all three,
          so it discloses nothing about a case the caller cannot read;
        - the caller reads it but the write is the driver's (``driver_only``)
          and they do not drive it: ``CaseNotDriverError``, answered 403
          ``x-error-code: CASE_NOT_DRIVER``. Answering it 404, as the
          driver-only routes did, told a reader who can see the case listed
          that it does not exist — the one answer a client could not tell
          from a deletion;
        - the caller reads it but the write is the creator's
          (``creator_only``): ``AuthorizationError``, 403;
        - the caller may write it but it is being deleted or archived:
          ``CaseMarkedError``, 409 ``CASE_DELETE_IN_PROGRESS`` or
          ``CASE_ARCHIVED`` (``Case.require_unmarked``). Reading it stays open
          here; the routes refuse a read of an archived case's content.

        A repository failure propagates and the caller answers 5xx, never 404
        for a case that exists (the half-success-as-absence shape #1390 was
        about), and so does a failure resolving the caller's teams or the cases
        shared to them (``strict``): the listing collapses that arm to
        owner-only, which only shows less, but here an empty arm is a claim —
        "no such case" to a teammate, or "not the driver" to the driver.
        :meth:`get_case` raises on the same failures (#2996).

        ``driver_only`` / ``creator_only`` mean what they mean on
        :meth:`get_case`.
        """
        case = await self.repository.get(case_id)
        if not case or not await self._may_access(case, user_id, strict=True):
            raise NotFoundError("Case", case_id)
        if (driver_only or creator_only) and not await self._may_access(
            case,
            user_id,
            driver_only=driver_only,
            creator_only=creator_only,
            strict=True,
        ):
            if driver_only:
                raise CaseNotDriverError()
            raise AuthorizationError("Only the case's creator may do this")
        if driver_only or creator_only:
            case.require_unmarked()
        return case

    @trace("case_service_read_record")
    async def read_record(self, case_id: str, user_id: str) -> CaseRecord:
        """The text of the archive that counts, or an error, never an empty
        record (#3576). A failure of the database is raised untouched.

        A delete can take the archive away between its row and its objects, an undo
        can make the case live, and a new archive can count. So when it cannot be
        read, the case and the row are read once more, the caller's access included,
        and answer as they are then. It is logged only if the second look finds the
        same and no delete runs.
        """
        failed: Optional[ArchiveReadError] = None
        for _ in range(2):
            case = await self.require_case(case_id, user_id)
            if case.archived_at is None:
                raise CaseRecordError(CASE_RECORD_NOT_FOUND)
            try:
                async with get_db_session() as session:
                    archive = await archive_that_counts(
                        session, case.enterprise_id, case.case_id
                    )
                if archive is None:
                    raise ArchiveReadError(None, "no archive of an archived case")
                if failed and failed.archive_id == archive.archive_id:
                    raise failed
                text = await read_text(self.archive_storage, archive)
                return CaseRecord(archived_at=case.archived_at, text=text)
            except ArchiveReadError as error:
                again = failed is not None and failed.archive_id == error.archive_id
                failed = error
        if again and not (
            case.deleting_since
            or await self.delete_in_progress(case.case_id, case.enterprise_id)
        ):
            logger.error(
                "The record of case %s cannot be read: archive %s",
                case.case_id,
                failed.archive_id or "missing",
                exc_info=failed,
            )
        raise CaseRecordError(CASE_RECORD_UNAVAILABLE)

    @trace("case_service_update_case")
    async def update_case(
        self, case_id: str, updates: Dict[str, Any], user_id: Optional[str] = None
    ) -> bool:
        """
        Update case with access control.

        Writes ``title`` and ``description`` only; any other key (``state``
        included: state moves through the investigation and
        ``POST /cases/{case_id}/close``) is refused with
        ``ValidationException`` before anything is read or written (#2823).

        Each fresh load, not the access check's read, decides (#2825): the
        caller must still drive the case; a description on a case Gate 1
        opened meanwhile is the statement edit, and one on a case resolved or
        closed meanwhile is refused ``CASE_TERMINAL``. A title alone is
        written on a terminal case too (the title route names a resolved case
        still holding its placeholder), and is unconditional: it carries no
        version predicate, so it never conflicts with a turn's save.

        - **Metadata** (title, description): goes through the scoped
          ``update_metadata_fields`` repo method. Does NOT bump
          ``cases.version``, so an in-flight turn's save does not conflict
          with it. A changed description, the statement in force outside an
          investigation, carries the case outcome record folded over it in
          the same scoped write, only while the version it was folded from
          stands (``_write_metadata``, #2811).
        - **Statement edit** (description during INVESTIGATING, with any
          title alongside): goes through ``update_case_with_retry``, the
          versioned ``save`` path with OCC retry on conflict
          (``_edit_statement``).

        Args:
            case_id: Case identifier
            updates: Updates to apply (title, description)
            user_id: Optional user ID for access control

        Returns:
            True if update was successful

        Raises:
            ValidationException: a key other than ``title`` or ``description``.
            NotFoundError: the caller cannot read the case, or it was deleted
                while the update ran.
            CaseNotDriverError: the caller reads it but does not drive it: at
                the gate (#2806), or on a fresh load of either write path,
                every attempt, when the driver changed meanwhile (#2825).
            ConflictError: ``CASE_TERMINAL``, a description edit found the
                case resolved or closed; ``CASE_VERSION_CONFLICT``, either
                write lost its version race on every attempt (#2825).
        """
        if not case_id or not case_id.strip():
            raise ValidationException("Case ID cannot be empty")

        if not updates:
            raise ValidationException("Updates cannot be empty")

        unknown = sorted(set(updates) - {"title", "description"})
        if unknown:
            raise ValidationException(
                f"Cannot update {', '.join(unknown)}: only title and description"
            )

        try:
            # The access check, once: ``driver_only``, editing the case is one
            # of the driver's investigation writes (ADR-020 D2): a reader who
            # does not drive is refused ``CASE_NOT_DRIVER``, a caller who
            # cannot read the case ``CASE_NOT_FOUND`` (#2806). The writes then
            # reload through repository.get(), which checks no access, so each
            # fresh load re-checks the driver itself (``_write_metadata`` and
            # ``_edit_statement``'s mutator): a hand-off landing after this
            # read refuses the write (ADR-020 D4).
            await self.require_case(case_id, user_id, driver_only=True)
            await self._write_metadata(case_id, updates, user_id)

            logger.info(f"Updated case {case_id}")
            return True

        except (ValidationException, NotFoundError, AuthorizationError, ConflictError):
            # The access verdict or a conflict, up front or under the retry:
            # answered as what it is, never as a failed write.
            raise
        except Exception as e:
            logger.error(f"Failed to update case {case_id}: {exception_log_name(e)}")
            raise ServiceException(f"Case update failed: {str(e)}") from e

    async def set_runbook_use(
        self,
        case_id: str,
        user_id: str,
        *,
        use_runbooks: bool,
        use_builtin_runbooks: bool,
    ) -> None:
        """See ``ICaseService.set_runbook_use``. The write asks the same
        conditions again, so one that wrote nothing met a change after the
        read: the next read names it."""
        for _attempt in range(2):
            case = await self.require_case(case_id, user_id, driver_only=True)
            if case.is_terminal:
                raise _terminal_refusal(case_id, case.state)
            if await self.repository.update_runbook_use(
                case_id,
                driver_id=user_id,
                use_runbooks=use_runbooks,
                use_builtin_runbooks=use_builtin_runbooks,
            ):
                return
        raise _version_conflict(case_id, "its runbook settings were changed")

    async def _write_metadata(
        self, case_id: str, updates: Dict[str, Any], user_id: Optional[str]
    ) -> None:
        """The scoped metadata write, which never bumps ``cases.version``. A
        changed description is the statement in force outside an
        investigation (``current_statement``), so the case outcome record is
        folded over it and written in the same scoped UPDATE, only while the
        version it was folded from stands; a write that lost that race folds
        again (#2811). An unchanged description is not written: the title is,
        alone. Its disagreements are counted once, after the write.

        Each fresh load decides (#2825): a caller who no longer drives the
        case is refused ``CASE_NOT_DRIVER``; a case marked meanwhile is refused
        for its mark (a title alone has no version predicate the mark would
        fail); a description on a terminal case is refused ``CASE_TERMINAL``,
        and on an investigation it is the problem statement, handed to
        ``_edit_statement``. A title alone is written whatever the state,
        without a version predicate."""
        from faultmaven.core.investigation.outcome import (
            disagreement_keys,
            record_case_outcome,
            report_saved_disagreements,
        )

        title, description = updates.get("title"), updates.get("description")
        for _attempt in range(3):
            case = await self.repository.get(case_id)
            if case is None:
                raise NotFoundError("Case", case_id)
            if user_id and case.effective_driver_id != user_id:
                raise CaseNotDriverError()
            case.require_unmarked()
            if "description" in updates:
                if case.state.is_terminal:
                    raise _terminal_refusal(case_id, case.state)
                if case.state == CaseState.INVESTIGATING:
                    return await self._edit_statement(case_id, updates, user_id)
            stored, loaded = case.description, disagreement_keys(case.progress.outcome)
            if description is not None:
                try:
                    case.description = description
                except ValueError as exc:
                    raise ValidationException(f"description: {exc}") from exc
            if case.description == stored:
                # Nothing for the record: the title alone. A description
                # written here, unguarded, could land beside the record of a
                # concurrent edit's.
                if title is not None:
                    await self.repository.update_metadata_fields(case_id, title=title)
                return
            record_case_outcome(case, at=WritePoint.METADATA)
            if await self.repository.update_metadata_fields(
                case_id,
                title=title,
                description=description,
                outcome=case.progress.outcome,
                expected_version=case.version,
            ):
                report_saved_disagreements(case_id, loaded, case.progress.outcome)
                return
        raise _version_conflict(case_id, "its description was edited")

    async def _edit_statement(
        self, case_id: str, updates: Dict[str, Any], user_id: Optional[str]
    ) -> None:
        """The statement edit during an investigation: the description is the
        problem statement, held in three stores (description, the
        verification record, the causal graph's PROBLEM node) that only
        ``edit_statement`` keeps aligned. A versioned save with OCC retry; a
        title in the same call rides along on it."""
        from faultmaven.core.investigation.problem_status import (
            edit_statement,
            edit_statement_refusal,
        )
        from faultmaven.modules.case.exceptions import (
            CaseNotFoundError,
            StaleCaseException,
        )
        from faultmaven.modules.case.utils import update_case_with_retry

        async def apply(case: Case) -> None:
            # Re-checked on every fresh load: a reassignment that landed after
            # the gate bumped ``version``, so the retry reloads — and must not
            # then write as a driver the caller no longer is (ADR-020 D4).
            if user_id and case.effective_driver_id != user_id:
                raise CaseNotDriverError()
            if case.state.is_terminal:
                raise _terminal_refusal(case_id, case.state)
            for key, value in updates.items():
                if key == "description" and case.state == CaseState.INVESTIGATING:
                    refusal = edit_statement_refusal(case, value or "")
                    if refusal:
                        raise ValidationException(f"description: {refusal}")
                    edit_statement(case, value)
                else:
                    setattr(case, key, value)

        try:
            await update_case_with_retry(self.repository, case_id, apply)
        except CaseNotFoundError:
            # Deleted between the gate and the retry's fresh load: the answer
            # an absent case gets, as ``close_case`` gives it.
            raise NotFoundError("Case", case_id)
        except StaleCaseException:
            raise _version_conflict(case_id, "its statement was edited")

    @trace("case_service_get_or_create_case_for_session")
    async def get_or_create_case_for_session(
        self,
        session_id: str,
        user_id: Optional[str] = None,
        force_new: bool = False,
        title: Optional[str] = None,
    ) -> str:
        """
        Get existing case for session or create new one

        Args:
            session_id: Session identifier
            user_id: Optional user identifier
            force_new: Force creation of new case
            title: Optional case title (default: auto-generated)

        Returns:
            Case ID
        """
        if not session_id or not session_id.strip():
            raise ValidationException("Session ID cannot be empty")

        try:
            # Try to get existing case for session if not forcing new
            if not force_new and self.session_store:
                existing_case_id = None
                try:
                    existing_case_id = await self.session_store.get(
                        session_pointer_key(session_id)
                    )
                except Exception as e:
                    logger.warning(
                        f"Failed to get existing case for session: {exception_log_name(e)}"
                    )
                # Verify the case still exists and is accessible. Outside the
                # store's ``except``: a failed case read raises, since it is
                # not an absent case and must not create a new one (#2996).
                if existing_case_id and await self.get_case(existing_case_id, user_id):
                    logger.debug(
                        f"Using existing case {existing_case_id} for session {session_id}"
                    )
                    return existing_case_id

            # Create new case - pass title as-is to trigger auto-generation when None
            case = await self.create_case(
                title=title,  # None triggers Case-YYMMDD-N auto-generation
                description="Auto-created case for troubleshooting session",
                owner_id=user_id,
                session_id=session_id,
            )

            logger.info(f"Created new case {case.case_id} for session {session_id}")
            return case.case_id

        except ValidationException:
            raise
        except Exception as e:
            logger.error(
                f"Failed to get/create case for session {session_id}: {exception_log_name(e)}"
            )
            raise ServiceException(f"Case management failed: {str(e)}") from e

    @trace("case_service_link_session_to_case")
    async def link_session_to_case(
        self, session_id: str, case_id: str, user_id: Optional[str]
    ) -> bool:
        """
        Link a session to an existing case

        Args:
            session_id: Session identifier
            case_id: Case identifier
            user_id: The caller. REQUIRED — no default, so a caller cannot
                omit it and silently resolve unscoped. ``None`` is still
                accepted for an internal caller with no user, but it has to
                be passed on purpose.

        Returns:
            True if the link was made and persisted

        Raises:
            NotFoundError: ``user_id`` cannot read the case.
            CaseNotDriverError: ``user_id`` reads it but does not drive it
                (#2806).

            Both are raised rather than returned as ``False`` so a caller can
            tell "you may not have this" from "the link failed", which are a
            404 or 403 and a 500 respectively; conflating them is what made
            this endpoint report a working resume as an absence (#1390).
        """
        if not session_id or not case_id:
            raise ValidationException("Session ID and Case ID are required")

        try:
            # The access gate lives HERE, not in the handler (#1398).
            #
            # This resolved the case with a bare ``repository.get(case_id)`` —
            # no caller, no ownership, no share — so any authenticated user
            # could attach a session to any case the tenant could see (#1393).
            # A route-level gate closed that for the one route that existed,
            # and left it open for the next caller: both this member and
            # ``resume_case_in_session`` are on ``ICaseService``, reachable by
            # another route, the Slack agent or an ``fm-*`` CLI.
            #
            # It also replaces the existence check rather than adding to it:
            # ``require_case`` loads the case and answers both questions, so
            # the pair used to be two full loads of the same row per resume.
            #
            # DRIVER only. The link writes ``cases.last_activity`` and moves
            # the session's current-case pointer: a resume is an investigation
            # write, the driver's (ADR-020 D2), matching the turn's own gate.
            #
            # A repository outage raises, not ``NotFoundError``, so the route
            # never answers 404 for a case that exists and is reachable.
            await self.require_case(case_id, user_id, driver_only=True)

            # Update last activity timestamp via repository
            await self.repository.update_activity_timestamp(case_id)

            # Update session store with case reference.
            #
            # The pointer IS the link this records: the key
            # `get_or_create_case_for_session` reads to decide which case a
            # session is working (nothing in production calls it, and a turn
            # names its case, #3131). So a write that did not happen is a link
            # that did not happen, and reporting "Case resumed in session" for
            # it would be false. The failure used to be a `logger.warning`
            # followed by an unconditional `return True`: the mirror of the bug
            # #1390 fixed on this path (404 on a resume that worked), a false
            # answer in the other direction, though no client calls this route
            # today, so it is the response's truth at stake, not a user's.
            if not self.session_store:
                logger.error(
                    f"Cannot link session {session_id} to case {case_id}: "
                    "no session store is configured"
                )
                return False

            try:
                await self.session_store.set(
                    session_pointer_key(session_id),
                    case_id,
                    ttl=86400,  # 24 hours
                )
            except Exception as e:
                logger.error(
                    f"Failed to update session store: {exception_log_name(e)}",
                    exc_info=e,
                )
                return False

            logger.info(f"Linked session {session_id} to case {case_id}")
            return True

        except (ValidationException, NotFoundError, AuthorizationError, ConflictError):
            # NotFoundError / CaseNotDriverError are the ACCESS verdict, not a
            # link failure. The bare handler below converts anything it
            # catches into False, which the
            # route reads as "the link failed" — a 500 for a request that
            # should be a 404.
            raise
        except Exception as e:
            logger.error(
                f"Failed to link session to case: {exception_log_name(e)}",
                exc_info=e,
            )
            return False

    @trace("case_service_get_conversation_context")
    async def get_case_conversation_context(self, case_id: str, limit: int = 10) -> str:
        """
        Get formatted conversation context for LLM

        Args:
            case_id: Case identifier
            limit: Maximum number of messages to include

        Returns:
            Formatted conversation context string
        """
        if not case_id:
            return ""

        try:
            # Get messages via repository - it handles pagination
            messages = await self.repository.get_messages(case_id, limit=limit)
            if not messages:
                return ""

            # Format for LLM context
            context_lines = ["Previous conversation in this troubleshooting case:"]

            for i, msg_dict in enumerate(messages[:-1], 1):  # Exclude current query
                try:
                    created_at = parse_utc_timestamp(msg_dict.get("created_at"))
                    timestamp = created_at.strftime("%H:%M") if created_at else "??:??"
                    # Use 'role' field from database schema.
                    # Values: "user" | "assistant" | "system" (enforced by the
                    # case_messages_role_check DB CHECK and MessageRole enum).
                    role = msg_dict.get("role", "system")
                    content = msg_dict.get("content", "")

                    if role == "user":
                        # A marker the SERVER wrote for a turn carrying no user
                        # message is not user content, and this context feeds
                        # the auto-titler's signal extraction — a case would
                        # otherwise be named after a placeholder (#1434).
                        if is_server_written_user_row(msg_dict):
                            continue
                        context_lines.append(f"{i}. [{timestamp}] User: {content}")
                    elif role == "assistant":
                        # The assistant mirror of the rule above (#1451): a
                        # placeholder the server wrote in place of an answer
                        # ("[Response withheld by safety filter]") is not what
                        # the case is about and must not become title signal.
                        # Skipped rather than marked — this context is title
                        # input, not a transcript the model continues from.
                        if is_server_written_assistant_row(msg_dict):
                            continue
                        # Truncate long assistant responses
                        truncated = (
                            content[:200] + "..." if len(content) > 200 else content
                        )
                        context_lines.append(
                            f"{i}. [{timestamp}] Assistant: {truncated}"
                        )
                    elif role == "system":
                        context_lines.append(f"{i}. [{timestamp}] System: {content}")
                except Exception as e:
                    logger.warning(
                        f"Failed to format message {i} in context: {exception_log_name(e)}"
                    )
                    continue

            if len(context_lines) > 1:  # More than just header
                context_lines.append("")  # Add spacing
                context_lines.append("Current query:")
                return "\n".join(context_lines)
            else:
                return ""

        except Exception as e:
            logger.warning(
                f"Failed to get conversation context for case {case_id}: {exception_log_name(e)}"
            )
            return ""

    @trace("case_service_resume_case")
    async def resume_case_in_session(
        self, case_id: str, session_id: str, user_id: Optional[str]
    ) -> bool:
        """
        Resume an existing case in a new session

        Args:
            case_id: Case identifier
            session_id: Session identifier
            user_id: The caller, forwarded to the access gate in
                ``link_session_to_case``.

        Returns:
            True if the case was resumed

        Raises:
            NotFoundError: the caller cannot read the case;
            CaseNotDriverError: the caller reads it but does not drive it
                (both raised by ``link_session_to_case``).
        """
        if not case_id or not session_id:
            raise ValidationException("Case ID and Session ID are required")

        try:
            # Note the argument order: this takes (case, session) and the
            # method it calls takes (session, case). Same two strings, no type
            # to tell them apart — pinned by an assert_awaited_once_with in the
            # tests for that reason.
            success = await self.link_session_to_case(session_id, case_id, user_id)

            if success:
                # The resume is the LINK; there is no conversation row for it.
                #
                # This used to build a `CaseMessage` carrying `session_id` and
                # `message_type=SYSTEM_EVENT` — neither of which the model
                # declares — while omitting the four fields it requires, so the
                # constructor raised, the handler below swallowed it, and this
                # method returned False on a resume that had ALREADY linked the
                # session. The route reads that as failure and answers 404
                # "Case not found or resume not permitted", so the caller was
                # told the case was gone while its session was in fact attached
                # to it.
                #
                # The write is removed rather than repaired: nothing reads the
                # `case_resumed` event (`SYSTEM_EVENT` had no other use in the
                # codebase), and a repaired one would post a `role: "system"`
                # row, which both clients render as a NOTICE in the transcript
                # — so "fixing" it would introduce user-visible chatter that no
                # deployment has ever emitted, under cover of a bug fix. The
                # event is recorded where it was already recorded: the log.
                logger.info(f"Resumed case {case_id} in session {session_id}")

            return success

        except (ValidationException, NotFoundError, AuthorizationError, ConflictError):
            raise
        except Exception as e:
            logger.error(
                f"Failed to resume case {case_id} in session {session_id}: {exception_log_name(e)}",
                exc_info=e,
            )
            return False

    @trace("case_service_hard_delete_case")
    async def hard_delete_case(
        self, case_id: str, user_id: Optional[str] = None
    ) -> CaseDeleteOutcome:
        """Delete a case completely, or fail and keep it (#1016); once the case is
        marked as being deleted, a failure is returned, not raised (#3566).

        First the delete writes the case's tombstone and reads its in-flight
        lease (``delete_gate``, #2096). A turn on the case, or a task one
        spawned (its settlement, upload links, vectorization, runbook
        conversion), holds the lease on any replica from before it writes
        anything to its end, and a title generation holds it while it
        generates and writes the title (#2580), so while one is in flight the
        delete refuses and clears nothing. A turn or a title generation that
        starts meanwhile reads the tombstone and refuses itself. The tombstone
        is renewed while the delete runs, and the delete removes it when it is
        refused or fails. Otherwise (a successful delete, or a removal that
        failed or never ran) it lapses 30 s after it was written or last
        renewed, and holds the case's turns and title generations off until
        then.

        Then it reads the ids its record names and writes ``requested``, before
        anything is cleared: only that record leads the finisher to the case. It
        clears the stores and commits the mark (``mark_deleting``), from which on
        the database refuses every write to the case. It clears the stores again,
        for a write that landed in between, and deletes the row, writing
        ``completed`` in the row's transaction. Whatever fails after the mark,
        ``finish_delete`` ends the delete if the row is still there. A delete of a
        case that is marked already starts at the second clearing.

        Every store that holds the case's data is cleared BEFORE the row, by
        ``store_erasers`` in their bound order: LLM traces, session pointers,
        runbook conversion, uploads, case vectors, PII registry, replayed
        answers (``idempotency:``, #2624). The traces go first, so a trace
        backend that is down from the start leaves the case untouched. An
        eraser composition bound only to raise goes before them all, so then
        nothing is cleared.
        The first eraser that raises is logged by store and ends the attempt, so
        the row stays.
        The row then goes in one transaction with its share rows and its
        ``case_deleted`` audit row (``ICaseRepository.delete``); child tables
        go by their FK cascade. A save of a copy loaded before the delete is
        refused rather than re-inserting it.

        Residual: writers that can land in a store after the erasers' last run:

        - a turn or a title generation whose lease write or tombstone read
          fails runs unguarded (ruled, 2026-11-04), and a delete that passes
          meanwhile can race it (``docs/operations/case-deletion.md``);
        - a holder whose process stalls past the lease's TTL without renewing
          it loses its lease;
        - from a member's loss from Redis (an eviction, a failover that loses
          data) until the holder's next successful renewal (every
          ``LEASE_RENEW_SECONDS``, 10 s), a delete can pass under running
          holders;
        - a resume (``link_session_to_case``) that passed its access check
          before the delete re-writes the session pointer: a resume is not a
          turn, and holds no lease;
        - a trace parked or still batched on another replica is invisible to the
          delete and can land after it (#2573);
        - a keyed POST that holds no lease can cache its answer for replay after
          the replay eraser read the case's index (#2624), and so can a keyed
          title call, which holds the lease while it generates and writes the
          title but caches its answer after it releases it (#2580).

        Returns:
            ``deleted``; ``will_finish`` when the case is marked and this call
            could not confirm that the delete ended: the row may be gone, as when
            its COMMIT landed and was not answered; ``not_creator`` when
            ``user_id`` can see the case but did not create it (delete is
            governance, ADR-020 D2).

        Raises NotFoundError when there is no such case, or ``user_id`` cannot see
        it (the route answers 204, as for a case already deleted): at the first
        read, or at the one after a refusal (the first two below).

        Raises, for a case not known to be marked:
            CaseWorkInProgress: work on the case is in flight, or another
                delete of it runs; nothing is cleared.
            CaseDeleteUnavailable: the lease store is unreachable, or
                ``requested`` was not confirmed; nothing is cleared.
            CommitOutcomeUnknown: the mark's COMMIT was not answered. The stores
                are cleared; the finisher ends the delete if the mark landed.
            Anything a store or the repository raises: the case is kept, and is
                not marked.
        """
        if not case_id:
            raise ValidationException("Case ID cannot be empty")

        case = await self.require_case(case_id, user_id)
        if user_id and case.user_id != user_id:
            logger.warning(
                f"User {user_id} denied delete access to case {case_id} "
                "(not the creator)"
            )
            return "not_creator"

        enterprise_id, attempt_id = case.enterprise_id, str(uuid4())
        cleared: Dict[str, int] = {}
        marked = case.deleting_since is not None
        try:
            async with self._deleting(case_id, enterprise_id):
                # Another delete may have marked it since it was loaded.
                marked = marked or case_id in await self.marked_for_deletion(
                    enterprise_id
                )
                if not marked:
                    await self._request_delete(
                        case_id, enterprise_id, user_id, attempt_id
                    )
                    await self._clear(case_id, enterprise_id, cleared)
                    await self.repository.mark_deleting(case_id)
                    marked = True
                await self._clear_and_delete(
                    case_id, enterprise_id, user_id, attempt_id, cleared
                )
        except Exception as e:
            if isinstance(e, (CaseWorkInProgress, CaseDeleteUnavailable)):
                marked = await self._marked_now(case_id, user_id, marked)
            if not marked:
                raise
            logger.error(
                f"The delete of case {case_id} is not confirmed; the finisher ends "
                f"it if the case is still there: {exception_log_name(e)}",
                exc_info=e,
            )
            return "will_finish"
        return "deleted"

    async def _marked_now(
        self, case_id: str, user_id: Optional[str], known: bool
    ) -> bool:
        """Whether the case this delete was refused is marked, read again as
        another delete may have marked it, or ended (``NotFoundError``);
        ``known`` when it cannot be read."""
        try:
            case = await self.require_case(case_id, user_id)
        except NotFoundError:
            raise
        except Exception as e:
            name = exception_log_name(e)
            logger.warning(f"Could not read case {case_id} again: {name}")
            return known
        return case.deleting_since is not None

    async def _request_delete(
        self,
        case_id: str,
        enterprise_id: str,
        user_id: Optional[str],
        attempt_id: str,
    ) -> None:
        """Write the delete's ``requested``, in no database transaction of the
        caller's, or raise ``CaseDeleteUnavailable`` when it is not confirmed."""
        ids = await self.record_ids(case_id) if self.record_ids else {}
        record = DeletionRecord(
            subject=Subject(kind="case", id=case_id, enterprise_id=enterprise_id),
            attempt_id=attempt_id,
            state="requested",
            requested_by=user_id,
            ids=ids,
        )
        try:
            await write_record(self.deletion_records, record)
        except DeletionRecordsError as e:
            raise CaseDeleteUnavailable() from e

    @asynccontextmanager
    async def _deleting(self, case_id: str, enterprise_id: str):
        """Hold the case's tombstone (``delete_gate``), and remove it when the
        body fails."""
        tombstone = None
        if self.delete_gate is not None:
            tombstone = await self.delete_gate.begin((enterprise_id, case_id))
        deleted = False
        try:
            yield
            deleted = True
        finally:
            if tombstone is not None:
                await tombstone.end(deleted=deleted)

    async def _clear(
        self,
        case_id: str,
        enterprise_id: str,
        cleared: Dict[str, int],
        start: Optional[BeforeStart] = None,
        traces: bool = True,
    ) -> None:
        """Run the erasers, adding what each removed to ``cleared``. ``traces``:
        the LLM traces too. With ``start`` each has a time limit, and the traces
        never raise."""
        for eraser in self.store_erasers:
            name = eraser.store_name
            if name == LLM_TRACES and (not traces or start and start.kept_traces):
                if traces:
                    start.kept_traces.add(case_id)
                continue
            try:
                async with asyncio.timeout(start.store_seconds if start else None):
                    removed = await eraser.erase_case(case_id, enterprise_id)
            except Exception:
                logger.error(f"Could not clear {name} for case {case_id}")
                if name == LLM_TRACES and start:
                    start.kept_traces.add(case_id)
                    continue
                raise
            cleared[name] = cleared.get(name, 0) + removed

    async def _clear_and_delete(
        self,
        case_id: str,
        enterprise_id: str,
        actor_user_id: Optional[str],
        attempt_id: str,
        cleared: Dict[str, int],
        start: Optional[BeforeStart] = None,
    ) -> bool:
        """Run the erasers, then delete the row; whether there was one. The
        caller holds the gate. The attempt's ``completed`` is written in the
        row's transaction, before its commit. ``cleared``: what the attempt has
        removed so far."""
        await self._clear(case_id, enterprise_id, cleared, start)

        async def completed(session: Any) -> None:
            record = DeletionRecord(
                subject=Subject(kind="case", id=case_id, enterprise_id=enterprise_id),
                attempt_id=attempt_id,
                state="completed",
                requested_by=actor_user_id,
                counts=cleared,
            )
            await write_record(self.deletion_records, record, session)

        deletion = CaseDeletion(
            case_id=case_id,
            enterprise_id=enterprise_id,
            actor_user_id=actor_user_id,
            cleared=cleared,
            not_configured=self.stores_not_configured,
        )
        deleted = await self.repository.delete(
            case_id, deletion=deletion, before_commit=completed
        )
        if deleted:
            logger.info(f"Hard deleted case {case_id}: cleared {cleared}")
        return deleted

    async def marked_for_deletion(self, enterprise_id: str) -> Set[str]:
        """The enterprise's cases marked as being deleted."""
        return await self.repository.list_marked_case_ids(enterprise_id)

    @trace("case_service_finish_delete")
    async def finish_delete(
        self, case_id: str, enterprise_id: str, start: Optional[BeforeStart] = None
    ) -> FinishOutcome:
        """Finish the delete of a marked case that stopped (#3566), as
        ``infrastructure/tasks/finish_deletes.py`` asks.

        ``nothing``, and nothing cleared, when the row is gone, is not marked,
        or is not ``enterprise_id``'s. The row is never loaded as a case, so one
        that no longer loads is finished too. Raises when a store, the record or
        the database failed: the row stays, and the next pass tries again."""
        if case_id not in await self.marked_for_deletion(enterprise_id):
            return "nothing"
        try:
            async with self._deleting(case_id, enterprise_id):
                deleted = await self._clear_and_delete(
                    case_id, enterprise_id, None, str(uuid4()), {}, start
                )
        except CaseWorkInProgress:
            return "later"
        return "finished" if deleted else "nothing"

    async def replay_delete(
        self,
        case_id: str,
        enterprise_id: str,
        ids: Mapping[str, Set[str]],
        start: Optional[BeforeStart] = None,
    ) -> FinishOutcome:
        """See ``IDeleteFinisher``. Every store is keyed by the case, so ``ids`` is
        not read. The traces are cleared only with a row: the delete that wrote
        ``completed`` had cleared them, and their store has no backup."""
        await self.repository.mark_deleting(case_id)
        outcome = await self.finish_delete(case_id, enterprise_id, start)
        if outcome == "nothing":
            await self._clear(case_id, enterprise_id, {}, start, traces=False)
        return outcome

    async def probe_stores(
        self, enterprise_id: str, start: Optional[BeforeStart] = None
    ) -> None:
        nobody = f"probe_{uuid4().hex}"
        await self._clear(nobody, enterprise_id, {}, start, traces=False)

    async def is_closed(
        self, case_id: str, enterprise_id: str, ids: Mapping[str, Set[str]]
    ) -> bool:
        if case_id in await self.marked_for_deletion(enterprise_id):
            return True
        return await self.repository.get(case_id) is None

    async def delete_in_progress(self, case_id: str, enterprise_id: str) -> bool:
        """Whether a delete of the case runs (``delete_gate``, #2510); ``False``
        with no gate, as a delete then holds no tombstone."""
        if self.delete_gate is None:
            return False
        return await self.delete_gate.deleting((enterprise_id, case_id))

    @property
    def archiver(self) -> CaseArchiver:
        """What ``fm-archive-cases`` archives with (``ICaseArchiver``)."""
        cleared = [
            e for e in self.store_erasers if e.store_name not in KEPT_BY_THE_TRIM
        ]
        return CaseArchiver(self.archive_storage, self.delete_gate, cleared)

    @property
    def archiving_undo(self) -> ArchivingUndo:
        """What ``fm-undo-case-archiving`` undoes with."""
        return ArchivingUndo(self.delete_gate)

    @trace("case_service_close_case")
    async def close_case(self, case_id: str, user_id: str) -> Case:
        """Close a case from the API surface (user-initiated, no chat gate).

        Routes through the engine's terminal executor
        (``execute_user_closure`` → ``_execute_closed_transition``) so the
        REST close and the chat-confirmed close share ONE closure rule:
        engine-derived closure_reason, ``closed_at`` stamped, action-history
        entry — all set atomically. The previous route mutated
        ``case.state`` directly, which the terminal-state validator rejects
        (#915).

        Driver-only write (ADR-020 D2): closing is an investigation write, so a
        reader who does not drive — the creator included, while someone else
        drives — is refused ``CaseNotDriverError`` (403 ``CASE_NOT_DRIVER``),
        and a caller who cannot read the case ``NotFoundError`` (#2806). The
        retry's mutator re-checks the driver on every fresh load, so a
        reassignment that lands between the pre-check and the write refuses
        the close instead of closing a case the caller no longer drives.

        Wrapped in ``update_case_with_retry`` so a concurrent save reloads
        and re-applies the closure; the mutator re-checks terminal state on
        each fresh load, so a close that lost the race to another terminal
        transition surfaces as a conflict instead of silently re-closing.

        Raises:
            NotFoundError: The caller cannot read the case.
            CaseNotDriverError: The caller reads it but does not drive it, at
                the gate or on a fresh load.
            ConflictError: ``CASE_TERMINAL``, the case is already resolved or
                closed; ``CASE_VERSION_CONFLICT``, the close lost its version
                race on every attempt (#2825).
        """
        from faultmaven.core.investigation.milestone_engine.stage_gates import (
            apply_held_relief_all,
        )
        from faultmaven.core.investigation.problem_status import cancel_revision
        from faultmaven.core.investigation.terminal_transitions import (
            execute_user_closure,
        )
        from faultmaven.modules.case.exceptions import (
            CaseNotFoundError,
            StaleCaseException,
        )
        from faultmaven.modules.case.utils import update_case_with_retry

        # 404 for a case the caller cannot read, 403 ``CASE_NOT_DRIVER`` for a
        # reader who does not drive it (#2806); a repository failure is a 5xx.
        case = await self.require_case(case_id, user_id, driver_only=True)

        if case.state.is_terminal:
            raise _terminal_refusal(case_id, case.state)

        async def apply(fresh: Case) -> None:
            if fresh.effective_driver_id != user_id:
                raise CaseNotDriverError()
            if fresh.state.is_terminal:
                raise _terminal_refusal(case_id, fresh.state)
            # A revision lapses before the close, its held relief answers
            # applied first (#3336): the executor's own lapse then finds none.
            lapsed = cancel_revision(
                fresh, via=AnswerVia.MENU, answer=AnswerKind.LAPSED
            )
            apply_held_relief_all(fresh, lapsed, {}, closing=True)
            execute_user_closure(fresh, user_id)

        # The retry helper's own exceptions subclass CaseException, which no
        # global handler maps — translate the two rare races to handled
        # types so they surface as 404/409, not 500.
        try:
            updated_case = await update_case_with_retry(self.repository, case_id, apply)
        except CaseNotFoundError:
            # Deleted between the pre-check and the retry's fresh load.
            raise NotFoundError("Case", case_id)
        except StaleCaseException:
            # Lost the version race max_attempts times; caller should
            # reload and re-decide (mirrors the turn route's OCC posture).
            raise _version_conflict(case_id, "closing")
        logger.info(
            f"Closed case {case_id} via API, " f"reason: {updated_case.closure_reason}"
        )
        return updated_case

    async def _resolve_user_team_ids(
        self, user_id: Optional[str], *, strict: bool = False
    ) -> List[str]:
        """The team ids a principal belongs to; ``[]`` when unwired or, outside
        ``strict``, on error.

        Gateway for the read paths (allowlist + team facet) so a request that
        needs both resolves membership once. The share path checks membership
        via the shared :func:`~faultmaven.modules.auth.contracts.is_team_member`
        predicate instead, keeping it in lockstep with the KB team-publish
        surface.
        The resolver JOINs ``team_members`` through the RLS-tenanted ``teams``
        table (see ``PostgreSQLTeamRepository``), so under the caller's org RLS
        context it returns only teams in that org — the case/team org boundary is
        enforced here, not left to a distant policy. Fail-safe: an error yields
        ``[]`` (owner-only reads / no facet) rather than leaking or crashing,
        except under ``strict``, where it propagates.
        """
        if not user_id or not self.team_service:
            return []
        try:
            return await self.team_service.list_all_user_team_ids(user_id)
        except Exception as e:  # noqa: BLE001
            if strict:
                raise
            logger.warning(
                f"Failed to resolve team ids for {user_id}: {exception_log_name(e)}"
            )
            return []

    @trace("case_service_list_user_cases")
    async def _resolve_shared_case_ids(
        self,
        user_id: Optional[str],
        team_ids: Optional[List[str]] = None,
        *,
        strict: bool = False,
    ) -> List[str]:
        """Resolve the case ids shared to any of ``user_id``'s teams.

        The "shared-to-my-teams" arm of the case read allowlist (ADR-013 §D4 /
        ADR-011 D3), the case analogue of ``resolve_shared_kb_ids``. Returns
        ``[]`` — collapsing the allowlist to owner-only — when there is no share
        repository, the principal belongs to no teams, or the request carries no
        organization. ``team_ids`` may be passed pre-resolved by a caller that
        already fetched membership (the team-filter path) to avoid a second
        lookup. Outside ``strict``, degrades gracefully on any resolution
        error: the owner arm still works, so a share-lookup failure narrows
        visibility (fail-closed) rather than leaking.

        The enterprise comes from the request-bound tenant context — the same
        value the case write path stamps and RLS scopes to — so a share row
        stamped with a foreign tenant is not an allowlist entry here. Under
        ADR-017 that match is the ENTERPRISE, which is exactly what lets one
        team span two organizations (D4).

        Read via ``get_current_tenant_id``, not ``get_current_enterprise_id``:
        the latter is total (the contextvar defaults to the Standalone
        sentinel), so a guard behind it can never fire, and under
        ``TENANT_PROVIDER=multi`` an execution context that never bound a tenant
        would silently pass the sentinel as the SQL predicate. **Deliberate
        choice of degrade over raise**: this arm already collapses to owner-only
        on every other failure, and narrowing an allowlist is fail-closed, so a
        tenantless context loses the shared-cases arm rather than failing the
        whole listing. The refusing counterpart, for paths that must not
        degrade, is ``api/v1/auth_dependencies.require_actor_enterprise``; both
        decide through the same ``usable_tenant_id`` predicate.

        ``strict`` (a single-case decision, :meth:`get_case` and
        :meth:`require_case`): a team or share lookup that FAILS propagates
        instead. On a listing an empty arm only
        shows less; on a gate it is the claim "no such case" or "not the
        driver", which a client acts on (#2806, the #944 rule). A tenantless
        context still collapses: the request front door refuses one before any
        route runs.
        """
        if not self.share_repository:
            return []
        if team_ids is None:
            team_ids = await self._resolve_user_team_ids(user_id, strict=strict)
        if not team_ids:
            return []
        enterprise_id = get_current_tenant_id()
        if not enterprise_id:
            logger.warning(
                "Case share allowlist collapsed to owner-only: execution context "
                "carries no usable tenant (user=%s)",
                user_id,
            )
            return []
        try:
            return await self.share_repository.list_resource_ids(
                resource_type="case",
                scope_type="team",
                scope_ids=team_ids,
                enterprise_id=enterprise_id,
            )
        except Exception as e:  # noqa: BLE001
            if strict:
                raise
            logger.warning(
                f"Failed to resolve shared case ids for {user_id}: {exception_log_name(e)}"
            )
            return []

    async def _share_case_with_team(
        self,
        *,
        case_id: str,
        team_id: str,
        enterprise_id: str,
        organization_id: Optional[str],
        created_by: Optional[str] = None,
    ) -> None:
        """Record a team share for a case (idempotent) — the write counterpart of
        the U9 read allowlist and the source of truth for team visibility
        (ADR-013 §D4), mirroring the KB write path's team share.

        No-ops when no share repository is wired. Cross-ENTERPRISE sharing is
        structurally impossible: the share carries the case's own
        ``enterprise_id`` and the read allowlist only ever resolves teams the
        requester belongs to (within their RLS-isolated enterprise), so a share
        to a foreign team is unreachable; RLS is the backstop.
        ``organization_id`` rides along as billing attribution and constrains
        nothing — which is precisely what lets a team span two organizations
        (ADR-017 D4).
        """
        if not self.share_repository:
            return
        await self.share_repository.share(
            resource_type="case",
            resource_id=case_id,
            scope_type="team",
            scope_id=team_id,
            enterprise_id=enterprise_id,
            organization_id=organization_id,
            created_by=created_by,
        )

    async def _auto_share_slack_case(self, case: Case) -> None:
        """Auto-share a Slack-originated case to its workspace Team (ADR-013 §D3).

        A Slack workspace maps to a Team, and the workspace's ``slack`` service
        account (the case owner) is a nominal member of that Team; sharing the
        case to every Team the owner belongs to makes the "visible to the whole
        team via Slack" promise real. Copilot cases don't take this path — they
        stay personal-until-shared.

        Inert in standalone: ``team_service`` is Cloud-only (unwired in
        single-tenant), so there is no workspace Team to resolve and the single
        local user already sees their own cases via the owner arm. Fail-safe — an
        auto-share error never blocks case creation, and *not* sharing is the safe
        direction (owner-only, never over-exposed); the share can be re-created.
        """
        if not self.team_service or not self.share_repository:
            return
        try:
            team_ids = await self.team_service.list_all_user_team_ids(case.user_id)
            if not team_ids:
                # Reached only in cloud (team_service is unwired in standalone),
                # where a Slack service account is expected to be a member of its
                # workspace Team. Zero teams means the case silently stays
                # owner-only instead of team-visible — surface it rather than
                # swallow, matching the account_kind path's posture.
                logger.warning(
                    "Slack case %s resolved no workspace Team; it stays "
                    "owner-only (Team membership misconfigured for owner %s)",
                    case.case_id,
                    case.user_id,
                )
                return
            for team_id in team_ids:
                await self._share_case_with_team(
                    case_id=case.case_id,
                    team_id=team_id,
                    enterprise_id=case.enterprise_id,
                    organization_id=case.organization_id,
                    created_by=case.user_id,
                )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                f"Slack case auto-share failed for {case.case_id}: {exception_log_name(e)}"
            )

    async def list_user_cases(
        self, user_id: str, filters: Optional[CaseListFilter] = None
    ) -> Tuple[List[CaseSummary], int]:
        """
        List cases for a user

        Args:
            user_id: User identifier
            filters: Optional filter criteria (state, source, team_id, limit,
                offset, include_empty, created_after, created_before) — the same
                list ``ICaseService.list_user_cases`` documents. It said
                ``status`` until now, a name the #405 rename removed from this
                very signature.

        Returns:
            Tuple of (case summaries for the requested page, total match count).
            The total reflects every filter the repository applies (state,
            source, ``include_empty``, the creation-date window, team scope) so
            the API can compute ``has_more`` soundly — it is NOT the length of
            the returned page.
        """
        if not user_id:
            raise ValidationException("User ID cannot be empty")

        try:
            # Get cases from repository
            status_filter = filters.state if filters else None
            source_filter = filters.source if filters else None
            team_filter = filters.team_id if filters else None
            # Pagination + include_empty are pushed into the repository query so
            # the returned page and the total count stay consistent (sound
            # pagination). Defaults mirror CaseListFilter when no filters given.
            limit = filters.limit if filters else 50
            offset = filters.offset if filters else 0
            include_empty = filters.include_empty if filters else True
            # The creation-date window goes down the same path, and for the
            # same reason: a bound applied here, after the repository
            # paginated, would thin an already-sliced page and disagree with
            # ``total``. Normalization to UTC happens at the repository
            # boundary (created_bounds.py), not here — this layer must not be
            # the only thing standing between a caller and asyncpg.
            created_after = filters.created_after if filters else None
            created_before = filters.created_before if filters else None
            # access=write (ADR-020 D8): the cases the caller drives, pushed into
            # the same WHERE clause so ``total`` describes the same set.
            driven_only = bool(filters and filters.access == CaseAccess.WRITE)
            # Resolve team membership once for both the facet and the allowlist.
            team_ids = await self._resolve_user_team_ids(user_id)
            # Filter-by-team facet (ADR-013 §D4): narrow to one Team's shares.
            # Resolving to an empty set (not a member / standalone) means "no
            # matches" — short-circuit rather than issue a query that can't match.
            restrict_case_ids: Optional[List[str]] = None
            if team_filter:
                restrict_case_ids = await self._resolve_team_filter_case_ids(
                    user_id, team_filter, team_ids=team_ids
                )
                if not restrict_case_ids:
                    return [], 0
            # owned ∪ shared-to-my-teams (ADR-013 §D4). Resolved in SQL, not
            # post-filter: paginating the owner-only set and then adding shares
            # in Python would break the page/total contract.
            shared_case_ids = await self._resolve_shared_case_ids(
                user_id, team_ids=team_ids
            )
            cases_list, total = await self.repository.list(
                user_id=user_id,
                state=status_filter,
                source=source_filter,
                limit=limit,
                offset=offset,
                shared_case_ids=shared_case_ids,
                restrict_case_ids=restrict_case_ids,
                include_empty=include_empty,
                created_after=created_after,
                created_before=created_before,
                driven_only=driven_only,
            )

            # NOTE: include_empty is applied in the repository query (above), not
            # as a Python post-filter — a post-slice filter would drop rows from
            # an already-paginated page and disagree with ``total``.

            # Convert to CaseSummary
            from faultmaven.models.api_models import CaseSummary

            # DEBUG: Log the types we are working with
            if cases_list:
                logger.debug(
                    f"DEBUG_CASE_LIST: Found {len(cases_list)} cases. First type: {type(cases_list[0])}"
                )

            summaries = []
            for case in cases_list:
                try:
                    summaries.append(CaseSummary.from_case(case))
                except Exception as e:
                    logger.error(
                        f"Failed to convert case {case.case_id} to summary: {exception_log_name(e)}"
                    )
                    # Continue best effort? Or fail? Best effort for list

            # Enrich with team shares (ADR-013 §D4) in one batched query — empty
            # in standalone (team sharing unwired).
            await self._enrich_summaries_with_team_shares(summaries)
            await self.fill_display_names(summaries)

            if summaries:
                logger.debug(
                    f"DEBUG_CASE_SUMMARIES: Returning {len(summaries)} summaries. First type: {type(summaries[0])}"
                )

            return summaries, total

        except Exception as e:
            logger.error(
                f"Failed to list cases for user {user_id}: {exception_log_name(e)}"
            )
            return [], 0

    async def list_all_cases(
        self, filters: Optional[CaseListFilter] = None
    ) -> Tuple[List[CaseSummary], int]:
        """List cases across ALL users (platform-admin read, single-tenant).

        Backs the platform-admin case view (ADR-012 D9). Unlike
        ``list_user_cases`` this passes ``user_id=None`` so the repository
        drops its per-user WHERE clause and returns every user's cases for the
        requested page, plus the total match count for pagination.
        Authorization and the metadata/content projection are enforced at the
        API layer; this method must only be reached for an admin, and returns
        full summaries (titles included) in every deployment. On PostgreSQL,
        row-level security still scopes the result to the bound ENTERPRISE,
        which under ``TENANT_PROVIDER=single`` is every row there is. Under
        ``multi`` it would be one enterprise's, so the API layer serves that
        deployment from the cross-enterprise metadata read
        (``ICaseMetadataReader``) and never from here.

        Repository errors propagate so the API surfaces a 5xx rather than
        masking a failure as an empty list (this is a diagnostic admin view).
        Per-case summary conversion is best-effort. ``include_empty`` is not
        honored here: filtering after the repository already paginated would
        make ``total_count`` and the page disagree, so the admin view lists
        every case (empties included) — the operator wants full visibility.

        Returns:
            Tuple of (case summaries for the page, total match count).
        """
        from faultmaven.models.api_models import CaseSummary

        status_filter = filters.state if filters else None
        source_filter = filters.source if filters else None
        limit = filters.limit if filters else 50
        offset = filters.offset if filters else 0

        cases_list, total = await self.repository.list(
            user_id=None,
            state=status_filter,
            limit=limit,
            offset=offset,
            source=source_filter,
            # An operator has to find an archived case to undo its archiving.
            include_archived=True,
        )

        summaries: List[CaseSummary] = []
        for case in cases_list:
            try:
                summaries.append(CaseSummary.from_case(case))
            except Exception as e:
                logger.error(
                    f"Failed to convert case {case.case_id} to summary: {exception_log_name(e)}"
                )

        # Enrich with team shares (ADR-013 §D4) in one batched query, as the
        # per-user list does; empty where team sharing is unwired.
        await self._enrich_summaries_with_team_shares(summaries)
        await self.fill_display_names(summaries)

        return summaries, total

    @trace("case_service_search_cases")
    async def search_cases(
        self, search_request: CaseSearchRequest, user_id: Optional[str] = None
    ) -> List[CaseSummary]:
        """
        Search cases with access control

        Args:
            search_request: Search criteria — ``query``, ``state``, ``team_id``
                and ``limit``. Every one of them reaches the repository query;
                a field read here and dropped below is the defect #1416
                records, and #1413 and faultmaven-dashboard#51 before it.
            user_id: Optional user ID for access control

        Returns:
            List of matching cases
        """
        try:
            # Resolve team membership once for both the facet and the allowlist.
            team_ids = await self._resolve_user_team_ids(user_id)
            # Filter-by-team facet (ADR-013 §D4): narrow to one Team's shares.
            # Empty resolution (not a member / standalone) → no matches.
            restrict_case_ids: Optional[List[str]] = None
            if search_request.team_id:
                restrict_case_ids = await self._resolve_team_filter_case_ids(
                    user_id, search_request.team_id, team_ids=team_ids
                )
                if not restrict_case_ids:
                    return []
            # Scope in the SQL query, not in Python: filtering after the
            # repository already applied its LIMIT would (a) drop the caller's
            # own matches when other users' cases fill the page, and (b) leak
            # every user's cases if user_id were ever falsy. Passing user_id
            # down adds `AND c.user_id = :user_id` to the WHERE clause; the
            # shared-case allowlist widens it to owned ∪ shared-to-my-teams.
            shared_case_ids = await self._resolve_shared_case_ids(
                user_id, team_ids=team_ids
            )
            # `state` goes down the same path as the scope, and for the same
            # reason: search applies its LIMIT in SQL, so a state narrowed here
            # would be narrowing an already-limited page — and would answer
            # "no matching cases" whenever the limit was filled by rows in other
            # states. It was declared on CaseSearchRequest and read by nothing
            # until #1416; the field being accepted was never the same thing as
            # the filter being applied.
            cases_list, total = await self.repository.search(
                query=search_request.query,
                user_id=user_id,
                state=search_request.state,
                limit=search_request.limit,
                shared_case_ids=shared_case_ids,
                restrict_case_ids=restrict_case_ids,
                driven_only=search_request.access == CaseAccess.WRITE,
            )

            # Convert to CaseSummary
            from faultmaven.models.api_models import CaseSummary

            summaries = [CaseSummary.from_case(case) for case in cases_list]

            # Enrich with team shares (ADR-013 §D4); empty in standalone.
            await self._enrich_summaries_with_team_shares(summaries)
            await self.fill_display_names(summaries)

            return summaries

        except Exception as e:
            logger.error(f"Failed to search cases: {exception_log_name(e)}")
            return []

    @trace("case_service_get_analytics")
    async def get_case_analytics(self, case_id: str) -> Dict[str, Any]:
        """
        Get case analytics and metrics

        Args:
            case_id: Case identifier

        Returns:
            Case analytics dictionary
        """
        try:
            # Delegate to repository - it computes analytics efficiently
            return await self.repository.get_analytics(case_id)

        except Exception as e:
            logger.error(
                f"Failed to get analytics for case {case_id}: {exception_log_name(e)}"
            )
            return {}

    async def get_case_health_status(self) -> Dict[str, Any]:
        """
        Get case service health status and metrics

        Returns:
            Health status dictionary
        """
        try:
            # Get some basic metrics
            return {
                "service_status": "healthy",
                "repository_connected": self.repository is not None,
                "session_store_connected": self.session_store is not None,
                "max_cases_per_user": self.max_cases_per_user,
            }

        except Exception as e:
            logger.error(f"Failed to get case service health: {exception_log_name(e)}")
            return {"service_status": "unhealthy", "error": str(e)}

    # Message and Query Management Methods
    # Following design principles: delegate to case_store, proper error handling, interface compliance

    @trace("case_service_count_user_cases")
    async def count_user_cases(
        self, user_id: str, filters: Optional[CaseListFilter] = None
    ) -> int:
        """
        Count total cases for a user

        Used for pagination in list_user_cases endpoint.

        Args:
            user_id: User identifier
            filters: Optional filter criteria

        Returns:
            Total number of cases for the user
        """
        if not user_id:
            raise ValidationException("User ID is required")

        try:
            # list_user_cases returns the repository's true total match count
            # (all filters applied, before pagination) — use it directly rather
            # than counting a single page's rows.
            _, count = await self.list_user_cases(user_id, filters)

            logger.debug(f"Counted {count} cases for user {user_id}")
            return count

        except ValidationException:
            raise
        except Exception as e:
            logger.error(
                f"Failed to count cases for user {user_id}: {exception_log_name(e)}"
            )
            return 0  # Graceful degradation for pagination

    @trace("case_service_get_case_messages_enhanced")
    async def get_case_messages_enhanced(
        self,
        case_id: str,
        limit: int = 50,
        offset: int = 0,
        include_debug: bool = False,
    ) -> "CaseMessagesResponse":  # noqa: F821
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
        if not case_id:
            raise ValidationException("Case ID is required")

        # Import here to avoid circular dependencies
        import time

        from faultmaven.models.api import (
            MESSAGE_PARSE_FAILED,
            CaseMessagesResponse,
            Message,
            MessageRetrievalDebugInfo,
            debug_error,
        )

        start_time = time.time()
        debug_info = None
        storage_errors = []
        message_parsing_errors = 0

        # ONE load: the rows and ``turn_history`` are two halves of one
        # answer here (#1387) — the per-row investigation turn is computed
        # from the history — and two reads could return two snapshots.
        #
        # A failure of this read propagates as itself (#2333): a database
        # timeout, a vanished case or any other failure is the route's error
        # status, never an empty transcript answered 200.
        case = await self.repository.get(case_id)
        if not case:
            # Deleted between the route's access check and this read.
            raise NotFoundError("Case", case_id)

        # Count from the stored rows and convert only the PAGE. Converting
        # everything just to take a length built and validated a pydantic
        # model for every message in the case on every page a client
        # scrolled — 2000 of them at ``limit=50`` to keep 50.
        total_count = len(case.messages)
        page_rows = case.messages[offset : offset + limit]

        # Built once for the whole page rather than per row: each lookup
        # bisects it, and rebuilding it per row would walk the history
        # again for every message.
        aside_turns = case.out_of_band_turns

        # Convert each stored row to the API Message format. A row that cannot
        # be loaded or converted is skipped and counted, not the whole page.
        messages = []
        for row in page_rows:
            try:
                case_msg = _case_message_from(case, row)
                # CaseMessage already has 'role' field, use it directly
                # No need to map from message_type (that field doesn't exist in CaseMessage)
                role = case_msg.role if hasattr(case_msg, "role") else "system"

                # Format created_at
                created_at_str = None
                if case_msg.created_at:
                    try:
                        if hasattr(case_msg.created_at, "isoformat"):
                            created_at_str = to_json_compatible(case_msg.created_at)
                        else:
                            created_at_str = str(case_msg.created_at)
                    except Exception as e:
                        logger.warning(
                            f"Failed to format created_at for message {case_msg.message_id}: {exception_log_name(e)}"
                        )
                        created_at_str = str(case_msg.created_at)

                # Create API Message object
                # Per case-storage-design.md Section 4.7, use "created_at" field
                # The ordinal a client prints as "Turn N" (#1387).
                # Derived from ``turn_history``, the same source
                # ``Case.investigation_turn_count`` uses, so the label a
                # client shows on the live row and the one it shows for
                # that row after a reload cannot disagree.
                #
                # None for a ``system`` row, which owns no turn: those are
                # background-job notices (runbook conversion), stamped with
                # whichever turn happened to be OPEN when the job finished
                # — so a number on them asserts membership in an exchange
                # they had no part in. Both clients suppress that today in
                # their own code (``ChatWindow`` calls its formatter
                # without a turn; the Dashboard's ``transcriptTurnNumbers``
                # returns null), which is the duplicated rule a
                # server-computed field exists to remove.
                investigation_turn = (
                    None
                    if role == "system"
                    else case.investigation_turn_at(
                        case_msg.turn_number, asides=aside_turns
                    )
                )

                # The KB context this turn's prompt carried is published
                # typed, as ``sources``, and not a second time inside
                # ``metadata``.
                row_metadata = dict(case_msg.metadata)
                kb_sources = _published_sources(
                    row_metadata.pop(MESSAGE_METADATA_KB_SOURCES, None),
                    message_id=case_msg.message_id,
                )

                api_message = Message(
                    message_id=case_msg.message_id,
                    turn_number=case_msg.turn_number,
                    investigation_turn=investigation_turn,
                    role=role,
                    content=case_msg.content,
                    created_at=created_at_str,
                    author_id=case_msg.author_id,
                    token_count=case_msg.token_count,
                    metadata=row_metadata,
                    sources=kb_sources,
                )
                messages.append(api_message)

            except Exception as e:
                message_parsing_errors += 1
                logger.warning(
                    "Failed to convert message %s of case %s: %s",
                    (
                        row.get("message_id", "unknown")
                        if isinstance(row, dict)
                        else "unknown"
                    ),
                    case_id,
                    exception_log_name(e),
                )
                if include_debug:
                    storage_errors.append(debug_error(MESSAGE_PARSE_FAILED, e))

        # Calculate performance metrics
        processing_time_ms = int((time.time() - start_time) * 1000)

        # Create debug info if requested.
        #
        # The fields are ``MessageRetrievalDebugInfo``'s own. They used to
        # be a different set entirely — ``storage_backend``,
        # ``total_messages_in_storage``, ``messages_requested``,
        # ``offset_used``, ``processing_time_ms`` — none of which the model
        # declares, and none of which is the REQUIRED
        # ``redis_operation_time_ms``. Pydantic ignored the extras and
        # refused the omission, so ``include_debug=true`` raised a
        # ValidationError here and a documented query parameter answered 500.
        if include_debug:
            debug_info = MessageRetrievalDebugInfo(
                redis_key=f"case:{case_id}:messages",
                redis_operation_time_ms=processing_time_ms,
                storage_errors=storage_errors,
                message_parsing_errors=message_parsing_errors,
            )

        # ``retrieved_count`` is the rows returned; ``has_more`` and
        # ``next_offset`` count the rows the page CONSUMED, skipped ones
        # included, so the next page neither repeats nor drops a row.
        retrieved_count = len(messages)
        consumed = offset + len(page_rows)
        has_more = consumed < total_count

        # Create and return response
        response = CaseMessagesResponse(
            messages=messages,
            total_count=total_count,
            retrieved_count=retrieved_count,
            has_more=has_more,
            next_offset=consumed if has_more else None,
            debug_info=debug_info,
        )

        logger.debug(
            f"Retrieved {retrieved_count}/{total_count} messages for case {case_id} "
            f"in {processing_time_ms}ms"
        )

        return response

    # ============================================================
    # Case Team-Sharing Operations (ADR-013 §D4)
    # ============================================================
    #
    # Team sharing is the canonical case-visibility model: a case is visible to
    # its owner and to members of any Team it is shared to via ``resource_shares``
    # (the read counterpart is ``_resolve_shared_case_ids`` /
    # ``case_scope_where``). It replaced the pre-ADR-013 per-user participant
    # model (``share_case``/``unshare_case``/``get_case_participants``), which was
    # unreachable (no client), non-functional (its ``case_participants`` table +
    # ``upsert_case_participant`` SQL function never existed in the clean
    # baseline), and contradicted this model — retired here.
    #
    # All operations are Cloud-only: ``team_service`` is unwired in standalone
    # (single implicit team), so they raise a clear "not available" rather than
    # silently no-op.

    @trace("case_service_get_case_team_ids")
    async def get_case_team_ids(self, case_id: str) -> List[str]:
        """Team ids a single case is shared to (``[]`` when sharing is unwired).

        Used by the case-detail read path to populate ``CaseDetail.shared_team_ids``;
        delegates to the batched resolver (single-id map) so the team-scope
        projection lives in exactly one place.
        """
        team_map = await self._resolve_case_team_ids_map([case_id])
        return team_map.get(case_id, [])

    async def _resolve_case_team_ids_map(
        self, case_ids: List[str]
    ) -> Dict[str, List[str]]:
        """Batch ``case_id -> team ids`` for a page of cases (one query, no N+1).

        Gated on ``team_service`` — team visibility is a Cloud feature, so this
        skips the query entirely in standalone and every case gets ``[]``.
        Ascending, so a case reads back its teams in the same order every time
        (the share lookup has no order of its own).
        """
        if not self.team_service or not self.share_repository or not case_ids:
            return {}
        shares_map = await self.share_repository.list_scopes_for_resources(
            "case", case_ids
        )
        return {
            cid: sorted(s.scope_id for s in shares if s.scope_type == "team")
            for cid, shares in shares_map.items()
        }

    async def _enrich_summaries_with_team_shares(
        self, summaries: List["CaseSummary"]
    ) -> None:
        """Populate ``shared_team_ids`` on a page of summaries in place.

        One batched share lookup for the whole page (no N+1); a no-op in
        standalone (``_resolve_case_team_ids_map`` returns ``{}``). Best-effort:
        an enrichment failure leaves ``shared_team_ids`` empty rather than
        failing the list.
        """
        if not summaries:
            return
        try:
            team_map = await self._resolve_case_team_ids_map(
                [s.case_id for s in summaries]
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                f"Failed to enrich cases with team shares: {exception_log_name(e)}"
            )
            return
        for summary in summaries:
            summary.shared_team_ids = team_map.get(summary.case_id, [])

    async def _resolve_team_filter_case_ids(
        self,
        user_id: Optional[str],
        team_id: str,
        team_ids: Optional[List[str]] = None,
    ) -> List[str]:
        """Case ids shared to ``team_id`` for the filter-by-team facet.

        Returns ``[]`` (→ empty result) unless the caller is a member of
        ``team_id``: you can only filter by a Team you belong to, so probing an
        arbitrary team id surfaces nothing. Empty in standalone (no team_service).
        ``team_ids`` may be passed pre-resolved to avoid re-fetching membership.
        Carries the same mandatory org predicate as ``_resolve_shared_case_ids``,
        resolved through the same ``get_current_tenant_id`` (so an unbound
        context under ``TENANT_PROVIDER=multi`` cannot pass the Standalone
        sentinel as a predicate), and degrades to the empty facet the same
        deliberate way.
        """
        if not user_id or not self.share_repository:
            return []
        if team_ids is None:
            team_ids = await self._resolve_user_team_ids(user_id)
        if team_id not in team_ids:
            return []
        enterprise_id = get_current_tenant_id()
        if not enterprise_id:
            logger.warning(
                "Team-filter facet resolved empty: execution context carries no "
                "usable tenant (user=%s, team=%s)",
                user_id,
                team_id,
            )
            return []
        return await self.share_repository.list_resource_ids(
            resource_type="case",
            scope_type="team",
            scope_ids=[team_id],
            enterprise_id=enterprise_id,
        )

    @trace("case_service_share_case_with_team")
    async def share_case_with_team(
        self, case_id: str, team_id: str, actor_user_id: str
    ) -> None:
        """Share a case with a Team (ADR-013 §D4), user-initiated.

        Only the case owner may share, and only with a Team they belong to. The
        membership check is what keeps the share within the case's enterprise:
        it resolves through the RLS-tenanted ``teams`` table (via the shared
        ``is_team_member`` predicate), so under the owner's enterprise RLS
        context membership contains only teams in that enterprise — a team from
        another enterprise is never a member and is rejected here, not merely
        masked at read time. The share row then carries the case's own
        ``enterprise_id``. Idempotent
        (re-sharing is a no-op).

        Raises:
            NotFoundError: the caller cannot read the case.
            ValidationException: sharing unavailable (standalone), caller is
                not the owner, or caller is not a member of ``team_id``.
        """
        if not self.team_service or not self.share_repository:
            raise ValidationException(
                "Team sharing is not available in this deployment"
            )
        # A case the caller cannot read is the 404 ``CASE_NOT_FOUND`` every case
        # route answers (#2806); it was a 403 "Case ... not found" here, and to
        # a reader of no share it confirmed the case through the creator check.
        case = await self.require_case(case_id, actor_user_id)
        if case.user_id != actor_user_id:
            raise ValidationException(
                "Only the case's creator can share it with a team"
            )
        case.require_unmarked()
        if not await is_team_member(self.team_service, actor_user_id, team_id):
            raise ValidationException(
                "You can only share a case with a team you belong to"
            )
        await self._share_case_with_team(
            case_id=case_id,
            team_id=team_id,
            enterprise_id=case.enterprise_id,
            organization_id=case.organization_id,
            created_by=actor_user_id,
        )
        logger.info(
            "Case %s shared with team %s by %s", case_id, team_id, actor_user_id
        )

    @trace("case_service_unshare_case_from_team")
    async def unshare_case_from_team(
        self, case_id: str, team_id: str, actor_user_id: str
    ) -> bool:
        """Remove a case's share to a Team (ADR-013 §D4). Creator-only.

        Returns True if a share row was removed (False if it wasn't shared).

        Raises:
            NotFoundError: the caller cannot read the case.
            ValidationException: sharing unavailable, or caller is not the
                owner.
        """
        if not self.team_service or not self.share_repository:
            raise ValidationException(
                "Team sharing is not available in this deployment"
            )
        # A case the caller cannot read is the 404 ``CASE_NOT_FOUND`` every case
        # route answers (#2806); it was a 403 "Case ... not found" here, and to
        # a reader of no share it confirmed the case through the creator check.
        case = await self.require_case(case_id, actor_user_id)
        if case.user_id != actor_user_id:
            raise ValidationException(
                "Only the case's creator can unshare it from a team"
            )
        # An archived case can still be unshared (ADR-014).
        if case.deleting_since:
            raise CaseBeingDeletedError(case_id)
        # Release FIRST (ADR-020 D3): the share row commits in its own store,
        # so the driver is handed back before the write that would cost them
        # their last read path. If the unshare then fails, the case has gone
        # back to its creator needlessly, audited, and the creator can
        # reassign it again. A second pass follows the write.
        await self.release_driver_for_unshare(case, team_id, actor_user_id)
        removed = await self.share_repository.unshare(
            resource_type="case",
            resource_id=case_id,
            scope_type="team",
            scope_id=team_id,
        )
        # The second pass (ADR-020 D3), on a FRESH load: a reassignment can
        # land between the first pass and the share write, and would leave its
        # new driver depending on the share just removed. The release is
        # conditional on the stored driver and audited, so this is idempotent.
        if removed:
            fresh = await self.repository.get(case_id)
            if fresh is not None:
                await self.release_driver_for_unshare(fresh, team_id, actor_user_id)
        if removed:
            logger.info(
                "Case %s unshared from team %s by %s",
                case_id,
                team_id,
                actor_user_id,
            )
        return removed
