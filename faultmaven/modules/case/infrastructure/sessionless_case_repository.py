"""Sessionless Case Repository Wrapper.

This wrapper implements the CaseRepository interface without holding a session instance.
It creates a new session for each operation using get_db_session() context manager.

This follows Architectural Design Principle 5 (Composition Root):
- Services never resolve their own dependencies
- No shared session state across requests
- Thread-safe and concurrent-request safe

Architecture:
    SessionlessCaseRepository (wrapper, holds no state)
    └── Uses get_db_session() → Creates dialect-specific repository per operation
        ├── SQLite: SQLiteCaseRepository (local deployment)
        └── PostgreSQL: PostgreSQLHybridCaseRepository (cloud deployment)

Deployment Agnostic (Principle 1):
- Local Deployment (Self-Host): Works with SQLite database via SQLiteCaseRepository
- Cloud Deployment (Enterprise): Works with PostgreSQL database via PostgreSQLHybridCaseRepository
- Database backend selected via DATABASE_URL configuration at startup
- Dialect detection happens at runtime to select the correct repository
"""

import builtins
import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any, Optional, Sequence

from faultmaven.exceptions import CommitOutcomeUnknown
from faultmaven.infrastructure.persistence.database import get_db_session
from faultmaven.modules.case.contracts import (
    BeforeCommit,
    Case,
    CaseDeletion,
    CaseDriverChange,
    CaseEntity,
    CaseState,
    DrivenCase,
    EntityType,
    Evidence,
    Hypothesis,
    Solution,
    TurnReceipt,
    TurnReceiptExistsError,
    UploadedFile,
)
from faultmaven.modules.case.exceptions import StaleCaseException
from faultmaven.modules.case.infrastructure.case_repository import CaseRepository
from faultmaven.utils.exception_name import exception_log_name

if TYPE_CHECKING:
    from faultmaven.modules.case.contracts import CaseOutcome, CaseReport, ReportType

logger = logging.getLogger(__name__)


def get_repository_for_session(session):
    """
    Factory function to create the appropriate repository based on database dialect.

    This implements the deployment-agnostic architecture:
    - SQLite → SQLiteCaseRepository (no PostgreSQL-specific features)
    - PostgreSQL → PostgreSQLHybridCaseRepository (optimized for PostgreSQL)

    Args:
        session: SQLAlchemy AsyncSession

    Returns:
        CaseRepository implementation appropriate for the database dialect
    """
    # Detect dialect from session's engine bind
    dialect_name = "sqlite"  # Default fallback
    try:
        if session.bind:
            dialect_name = session.bind.dialect.name
        elif hasattr(session, "get_bind"):
            bind = session.get_bind()
            if bind:
                dialect_name = bind.dialect.name
    except Exception as e:
        logger.warning(
            f"Failed to detect database dialect, defaulting to SQLite: {exception_log_name(e)}"
        )

    if dialect_name == "postgresql":
        from faultmaven.modules.case.infrastructure.postgresql_hybrid_case_repository.repository import (
            PostgreSQLHybridCaseRepository,
        )

        return PostgreSQLHybridCaseRepository(session)
    else:
        # SQLite or any other dialect - use SQLite-compatible repository
        from faultmaven.modules.case.infrastructure.sqlite_case_repository.repository import (
            SQLiteCaseRepository,
        )

        return SQLiteCaseRepository(session)


class SessionlessCaseRepository(CaseRepository):
    """
    Sessionless wrapper that selects dialect-specific repository at runtime.

    This wrapper creates a new database session for each operation,
    ensuring thread-safety and proper transaction isolation.

    Design:
    - Holds NO session instance (stateless)
    - Creates session per operation using context manager
    - Detects database dialect and delegates to appropriate repository:
      - SQLite → SQLiteCaseRepository
      - PostgreSQL → PostgreSQLHybridCaseRepository
    """

    def __init__(self):
        """Initialize sessionless repository (no dependencies)."""
        pass

    async def save(
        self,
        case: Case,
        *,
        reports: Sequence["CaseReport"] = (),
        receipt: Optional[TurnReceipt] = None,
    ) -> Case:
        """Save case with new session per operation.

        One session, so one transaction: the case, ``reports`` and ``receipt``
        commit together or not at all (#1882, #1888), under the tenant the
        session's BEGIN bound.

        Two failures here are not failures of the save, and are answered as
        what they are (#1888 A3). The caller, ``commit_turn_plan``, releases a
        turn's gates when this returns and cancels them when it raises, so
        what this returns decides whether a committed turn's follow-up work
        (the runbook conversion) runs:

        1. **After the commit.** The dialect repository's ``save`` commits and
           returns; leaving ``get_db_session`` then commits an empty
           transaction and closes the session, and either can raise (a
           connection dropped once the COMMIT was acknowledged). That raise is
           post-commit: it is logged and the saved case returned. This holds
           for keyed and unkeyed turns alike: lost-ack window 2.
        2. **Inside the commit.** A raise from the dialect repository's own
           ``db.commit()`` (PostgreSQL's connection lost mid-COMMIT) leaves
           the outcome unknown (``CommitOutcomeUnknown`` on its chain, #2813). For a keyed turn the receipt answers it: it is
           read back in a FRESH session, and if it is there under this key AND
           this ``turn_number`` the turn committed, so this returns normally.
           The enterprise contextvar is task-local and the settlement copies
           the request's context, so the probe runs under the turn's own RLS
           scope. Anything else re-raises. The probe never runs for an unkeyed
           turn: ``cases.version`` cannot answer the question under a
           concurrent writer, so an unkeyed in-commit failure stays ambiguous
           (a named residual).

        A ``StaleCaseException`` or ``TurnReceiptExistsError`` is never
        probed: either is the database's own answer that nothing of this save
        committed.

        Not closed here: a shutdown cancellation inside ``db.commit()``
        (window 1). ``CancelledError`` is not an ``Exception``, nothing can
        run in a dying loop, and the gate is cancelled; a retry after the
        restart replays the committed reply from its receipt.
        """
        saved: Optional[Case] = None
        try:
            async with get_db_session() as session:
                repo = get_repository_for_session(session)
                saved = await repo.save(case, reports=reports, receipt=receipt)
        except (StaleCaseException, TurnReceiptExistsError):
            raise
        except Exception as exc:
            if saved is not None:
                logger.warning(
                    "Case %s committed; closing its session then failed (%s). "
                    "The save stands.",
                    case.case_id,
                    exception_log_name(exc),
                )
                return saved
            if receipt is not None and await self._receipt_committed(case, receipt):
                logger.warning(
                    "Case %s: the commit raised (%s) but the turn's receipt is "
                    "in the database under its key and turn %d, so the turn "
                    "committed.",
                    case.case_id,
                    exception_log_name(exc),
                    receipt.turn_number,
                )
                case.mark_persisted(by_receipt=True)
                return case
            raise
        return saved

    async def _receipt_committed(self, case: Case, receipt: TurnReceipt) -> bool:
        """Whether ``receipt``'s turn committed, read back in a fresh session.

        A receipt under the same key is THIS turn's only when its
        ``turn_number`` matches too: the key alone could name an older turn
        whose receipt a retry missed. A probe that cannot answer is "no", so
        the caller re-raises the commit's own error.
        """
        try:
            stored = await self.get_turn_receipt(
                enterprise_id=case.enterprise_id,
                case_id=case.case_id,
                author_id=receipt.author_id,
                idempotency_key=receipt.idempotency_key,
            )
        except Exception as probe_error:  # noqa: BLE001 - the commit's error wins
            logger.warning(
                "Case %s: could not read the turn receipt back after a failed "
                "commit (%s)",
                case.case_id,
                exception_log_name(probe_error),
            )
            return False
        return stored is not None and stored.turn_number == receipt.turn_number

    async def get_turn_receipt(
        self,
        *,
        enterprise_id: str,
        case_id: str,
        author_id: str,
        idempotency_key: str,
    ) -> Optional[TurnReceipt]:
        """The receipt a committed keyed turn left, read in a new session."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.get_turn_receipt(
                enterprise_id=enterprise_id,
                case_id=case_id,
                author_id=author_id,
                idempotency_key=idempotency_key,
            )

    async def reassign_driver(
        self,
        case_id: str,
        *,
        driver_id: Optional[str],
        expected_version: int,
        change: CaseDriverChange,
    ) -> Optional[int]:
        """Versioned driver change plus its audit row, one session and so one
        transaction (ADR-020 D4)."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.reassign_driver(
                case_id,
                driver_id=driver_id,
                expected_version=expected_version,
                change=change,
            )

    async def update_runbook_use(
        self,
        case_id: str,
        *,
        driver_id: str,
        use_runbooks: bool,
        use_builtin_runbooks: bool,
    ) -> bool:
        """The case's runbook switches alone, in a new session."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.update_runbook_use(
                case_id,
                driver_id=driver_id,
                use_runbooks=use_runbooks,
                use_builtin_runbooks=use_builtin_runbooks,
            )

    async def release_driver(
        self, case_id: str, *, driver_id: str, change: CaseDriverChange
    ) -> bool:
        """Release plus its audit row, one session and so one transaction
        (ADR-020 D3)."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.release_driver(
                case_id, driver_id=driver_id, change=change
            )

    async def list_cases_driven_by(self, user_id: str) -> builtins.list[DrivenCase]:
        """Every case ``user_id`` drives by assignment, in a new session."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.list_cases_driven_by(user_id)

    async def count_cases_created_by(self, user_id: str) -> int:
        """How many cases ``user_id`` created, in a new session."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.count_cases_created_by(user_id)

    async def get(self, case_id: str) -> Case | None:
        """Get case with new session per operation."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.get(case_id)

    async def list_all_case_ids(self) -> list[str]:
        """Every case row's id, regardless of state (see CaseRepository)."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.list_all_case_ids()

    async def list_all_storage_refs(self) -> set[str]:
        """Every non-null uploaded_files.storage_ref (see CaseRepository)."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.list_all_storage_refs()

    async def list_by_user(
        self,
        user_id: str,
        limit: int = 100,
        offset: int = 0,
        status_filter: CaseState | None = None,
    ) -> tuple[list[Case], int]:
        """List cases with new session per operation."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.list_by_user(user_id, limit, offset, status_filter)

    async def list_marked_case_ids(self, enterprise_id: str) -> set[str]:
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.list_marked_case_ids(enterprise_id)

    async def mark_deleting(self, case_id: str) -> None:
        """The mark, in a new session. What leaving the session raises never hides
        how the mark's own COMMIT ended: it raises after one that landed, and
        renames one that timed out."""
        marked, unknown = False, None
        try:
            async with get_db_session() as session:
                try:
                    await get_repository_for_session(session).mark_deleting(case_id)
                    marked = True
                except CommitOutcomeUnknown as failure:
                    unknown = failure
                    raise
        except Exception as failure:
            if unknown is not None:
                raise unknown
            if not marked:
                raise
            name = exception_log_name(failure)
            logger.warning(f"Case {case_id} is marked; closing its session: {name}")

    async def delete(
        self,
        case_id: str,
        *,
        deletion: CaseDeletion,
        before_commit: Optional[BeforeCommit] = None,
    ) -> bool:
        """The row, its shares and its audit row: one session, one transaction
        (#1016)."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.delete(
                case_id, deletion=deletion, before_commit=before_commit
            )

    async def upsert_case_entities(
        self,
        case_id: str,
        evidence_id: str,
        entities: list[CaseEntity],
    ) -> None:
        """Phase 4 — see ``CaseRepository.upsert_case_entities``."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            await repo.upsert_case_entities(case_id, evidence_id, entities)

    async def find_entity(
        self,
        case_id: str,
        entity_value: str,
        entity_type: Optional[EntityType] = None,
    ) -> list[CaseEntity]:
        """Phase 4 — see ``CaseRepository.find_entity``."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.find_entity(case_id, entity_value, entity_type)

    async def list_top_entities(
        self,
        case_id: str,
        entity_type: EntityType,
        limit: int = 10,
    ) -> list[CaseEntity]:
        """Phase 4 — see ``CaseRepository.list_top_entities``."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.list_top_entities(case_id, entity_type, limit)

    async def search_by_keyword(
        self, user_id: str, keyword: str, limit: int = 50
    ) -> list[Case]:
        """Search cases with new session per operation."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.search_by_keyword(user_id, keyword, limit)

    async def add_evidence(self, case_id: str, evidence: Evidence) -> None:
        """Add evidence with new session per operation."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            await repo.add_evidence(case_id, evidence)

    async def add_hypothesis(self, case_id: str, hypothesis: Hypothesis) -> None:
        """Add hypothesis with new session per operation."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            await repo.add_hypothesis(case_id, hypothesis)

    async def add_solution(self, case_id: str, solution: Solution) -> None:
        """Add solution with new session per operation."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            await repo.add_solution(case_id, solution)

    async def get_by_ids(self, case_ids: list[str]) -> list[Case]:
        """Bulk get cases with new session per operation."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.get_by_ids(case_ids)

    # ============================================================
    # CaseRepository Abstract Methods (from case_repository.py)
    # ============================================================

    async def list(
        self,
        user_id: str | None = None,
        enterprise_id: str | None = None,
        state: CaseState | None = None,
        limit: int = 50,
        offset: int = 0,
        source: str | None = None,
        shared_case_ids: list[str] | None = None,
        restrict_case_ids: list[str] | None = None,
        include_empty: bool = True,
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        driven_only: bool = False,
        include_archived: bool = False,
    ) -> tuple[list[Case], int]:
        """List cases (filtered by user_id/state).

        enterprise_id is forwarded but does NOT scope reads — multi-tenant
        isolation is PostgreSQL RLS (ADR-010); see the underlying repositories.
        ``shared_case_ids`` widens owner-only scope to ``owned ∪ shared`` (§D4);
        ``restrict_case_ids`` narrows to one team's shares (filter-by-team).
        """
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            # EVERY argument by keyword, and that is load-bearing rather than
            # tidy. This wrapper is what is wired in at runtime, and a
            # positional forward binds by POSITION: inserting one parameter
            # into the underlying `list` ahead of `source` — exactly what this
            # change did to `search` — would silently bind `offset` to
            # `source` and `limit` to `offset`. `list_user_cases` wraps the
            # call in `except Exception: return [], 0`, so the endpoint would
            # answer "you have no cases" with nothing in the log. That is the
            # #405 failure, and it reached production once already.
            return await repo.list(
                user_id=user_id,
                enterprise_id=enterprise_id,
                state=state,
                limit=limit,
                offset=offset,
                source=source,
                shared_case_ids=shared_case_ids,
                restrict_case_ids=restrict_case_ids,
                include_empty=include_empty,
                created_after=created_after,
                created_before=created_before,
                driven_only=driven_only,
                include_archived=include_archived,
            )

    async def search(
        self,
        query: str,
        user_id: str | None = None,
        enterprise_id: str | None = None,
        state: CaseState | None = None,
        limit: int = 20,
        shared_case_ids: builtins.list[str] | None = None,
        restrict_case_ids: builtins.list[str] | None = None,
        driven_only: bool = False,
    ) -> tuple[builtins.list[Case], int]:
        """Search cases by text query (scoped by user_id).

        enterprise_id is forwarded but does NOT scope reads — multi-tenant
        isolation is PostgreSQL RLS (ADR-010); see the underlying repositories.
        ``state`` narrows to one lifecycle state, applied in the underlying
        repository's WHERE clause rather than here (see ``ICaseRepository``).
        ``shared_case_ids`` widens owner-only scope to ``owned ∪ shared`` (§D4);
        ``restrict_case_ids`` narrows to one team's shares (filter-by-team).
        """
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            # By keyword throughout — see the note on ``list`` above; the two
            # forwards have the same hazard and must not differ in how they
            # guard against it.
            return await repo.search(
                query=query,
                user_id=user_id,
                enterprise_id=enterprise_id,
                state=state,
                limit=limit,
                shared_case_ids=shared_case_ids,
                restrict_case_ids=restrict_case_ids,
                driven_only=driven_only,
            )

    async def add_message(self, case_id: str, message_dict: dict) -> bool:
        """Add a message to a case."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.add_message(case_id, message_dict)

    async def get_messages(
        self, case_id: str, limit: int = 50, offset: int = 0
    ) -> builtins.list[dict]:
        """Get messages for a case with pagination."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.get_messages(case_id, limit, offset)

    async def update_activity_timestamp(self, case_id: str) -> bool:
        """Update case last_activity_at timestamp."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.update_activity_timestamp(case_id)

    async def save_progress(self, case: Case) -> Case:
        """The versioned progress write, keeping ``updated_at`` (#2636)."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.save_progress(case)

    async def update_metadata_fields(
        self,
        case_id: str,
        *,
        title: str | None = None,
        description: str | None = None,
        outcome: "CaseOutcome | None" = None,
        expected_version: int | None = None,
    ) -> bool:
        """Scoped UPDATE of cosmetic metadata fields (no version bump)."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.update_metadata_fields(
                case_id,
                title=title,
                description=description,
                outcome=outcome,
                expected_version=expected_version,
            )

    async def update_evidence_vectorized(
        self, case_id: str, evidence_id: str, vectorized: bool
    ) -> bool:
        """Scoped update of the `vectorized` flag on one evidence row."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.update_evidence_vectorized(
                case_id, evidence_id, vectorized
            )

    async def delete_evidence(self, case_id: str, evidence_id: str) -> bool:
        """Explicit scoped delete of a single evidence row."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.delete_evidence(case_id, evidence_id)

    async def delete_uploaded_file(self, case_id: str, file_id: str) -> bool:
        """Explicit scoped delete of a single uploaded_file row."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.delete_uploaded_file(case_id, file_id)

    async def get_analytics(self, case_id: str) -> dict[str, Any]:
        """Compute analytics for a case."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.get_analytics(case_id)

    async def count_user_cases_on_date(self, user_id: str, date: Any) -> int:
        """Count cases created by user on a specific date."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.count_user_cases_on_date(user_id, date)

    # ============================================================
    # Report Operations
    # ============================================================

    async def add_report(self, report: "CaseReport") -> "CaseReport":
        """Save report to persistence layer."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.add_report(report)

    async def get_report(self, report_id: str) -> Optional["CaseReport"]:
        """Retrieve a report by ID."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.get_report(report_id)

    async def get_reports(
        self,
        case_id: str,
        report_type: Optional["ReportType"] = None,
        include_history: bool = False,
        only_current: bool = False,
    ) -> builtins.list["CaseReport"]:
        """Get reports for a case with optional filtering."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.get_reports(
                case_id, report_type, include_history, only_current
            )

    async def count_reports(
        self,
        case_id: str,
        report_type: Optional["ReportType"] = None,
    ) -> int:
        """Count persisted reports for a case (all versions)."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.count_reports(case_id, report_type)

    async def update_report(self, report: "CaseReport") -> "CaseReport":
        """Update an existing report."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.update_report(report)

    async def delete_report(self, report_id: str) -> bool:
        """Delete a report by ID."""
        async with get_db_session() as session:
            repo = get_repository_for_session(session)
            return await repo.delete_report(report_id)

    # Standalone evidence operations were removed in storage redesign 2026-04
    # phase 2. Evidence is case-tied only, accessed via `case.evidence`.

    # ============================================================
    # Agent Execution Operations (migrated from Agent module)
    # ============================================================
