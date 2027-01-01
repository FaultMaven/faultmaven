"""Case Repository for milestone-based investigation persistence.

This module provides the repository pattern for Case domain model persistence.
It abstracts database operations and provides clean interfaces for the service layer.
"""

import json
import logging
from abc import ABC, abstractmethod
from copy import deepcopy
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Set
from uuid import uuid4

from faultmaven.modules.case.domain.models.case import Case
from faultmaven.modules.case.domain.models.conclusion import (
    RootCauseConclusion,
    WorkingConclusion,
)
from faultmaven.modules.case.domain.models.deletion import BeforeCommit, CaseDeletion
from faultmaven.modules.case.domain.models.documentation import (
    DocumentationData,
    EscalationState,
)
from faultmaven.modules.case.domain.models.driver import (
    CaseDriverChange,
    DrivenCase,
)
from faultmaven.modules.case.domain.models.evidence import (
    CaseEntity,
    EntityType,
    UploadedFile,
)
from faultmaven.modules.case.domain.models.hypothesis import Hypothesis
from faultmaven.modules.case.domain.models.lifecycle import CaseAction, CaseState
from faultmaven.modules.case.domain.models.problem import (
    InquiryData,
    ProblemVerification,
)
from faultmaven.modules.case.domain.models.progress import InvestigationProgress
from faultmaven.modules.case.domain.models.solution import Solution
from faultmaven.modules.case.domain.models.turn import TurnProgress
from faultmaven.modules.case.domain.owned_models.turn_receipt import (
    TurnReceipt,
    TurnReceiptExistsError,
)

if TYPE_CHECKING:
    from faultmaven.modules.case.domain.models.outcome import CaseOutcome

    # Report models now owned by Case module - import from case domain models
    from faultmaven.modules.case.domain.owned_models.report import (
        CaseReport,
        ReportType,
    )


# ============================================================
# Repository Interface
# ============================================================

logger = logging.getLogger(__name__)


from faultmaven.modules.case.infrastructure.created_bounds import to_utc


class CaseRepository(ABC):
    """
    Abstract repository interface for Case persistence.

    Implementations:
    - SQLiteCaseRepository: Local deployment (SQLite)
    - PostgreSQLHybridCaseRepository: Cloud deployment (PostgreSQL)
    - InMemoryCaseRepository: Testing and development
    """

    #: Shape of a minted message id. Matches what every writer mints
    #: (``append_message_row`` builds ``msg_<uuid4 hex[:12]>``), so a row
    #: minted here is indistinguishable from one the live path wrote.
    _MESSAGE_ID_HEX = 12

    @staticmethod
    def _canonical_created_at(value: Any) -> str:
        """Return ``value`` as a ``T``-separated UTC ISO-8601 string.

        SQLite stores this column as TEXT and ORDERs BY it as text, so the
        SPELLING decides the transcript order: ``str(datetime)`` uses a space
        separator and ``' '`` (0x20) sorts before ``'T'`` (0x54), putting the
        row ahead of every ISO-8601 row in the case. Read-side repair cannot
        fix it — ``_load_messages`` normalises the separator, but ORDER BY has
        already run. So the canonical form is produced HERE, before the bind,
        whatever the caller supplied.
        """
        if isinstance(value, datetime):
            dt = value
        else:
            dt = datetime.fromisoformat(str(value).strip().replace(" ", "T"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()

    @classmethod
    def message_sort_key(cls, msg: Dict[str, Any]) -> tuple:
        """The order every reader of ``case_messages`` uses (#1428).

        ``(created_at, turn_number)`` — and deliberately NOT a
        ``message_id`` tiebreaker, which is the mistake an earlier revision of
        this made. A minted id is a uuid4: it carries no ordering information,
        so using it to break a tie picks a WINNER AT RANDOM. Measured on a
        same-turn pair sharing a timestamp, it rendered the assistant's answer
        before the user's question about half the time.

        Rows equal on ``(created_at, turn_number)`` are UNORDERED: no engine
        promises an order for a tie (PostgreSQL returns one in whatever order
        its plan produces), so no reader, test or caller may rely on one. No
        writer produces a tie in practice: each row is stamped by the wall
        clock at its own append (``append_message_row``), and the appends of
        one turn are separated by the turn's own processing. Only a backward
        clock step could make two equal. The no-``message_id`` rule is enforced
        for the SQL readers (``test_message_read_order_is_uniform.py``); for
        this key, used by the in-memory double, it rests on this docstring.

        ``created_at`` is canonicalised rather than ``str()``-ed, because
        ``str(datetime)`` uses a SPACE separator that sorts before every
        ISO-8601 row — the #1429 defect, which this method would otherwise
        reintroduce for any caller applying it to rows it did not just write.
        """
        created = msg.get("created_at")
        try:
            created_key = cls._canonical_created_at(created) if created else ""
        except (TypeError, ValueError):
            # Unsortable is not worth raising from inside a sort: a row that
            # got this far was accepted by ``normalise_message_row``.
            created_key = str(created or "")
        turn = msg.get("turn_number")
        try:
            turn_key = int(turn)
        except (TypeError, ValueError):
            # A non-numeric turn must not detonate inside ``list.sort`` and
            # take the whole aggregate save down with it — the opaque failure
            # ``normalise_message_row`` exists to replace with a named one.
            turn_key = 0
        return (created_key, turn_key)

    @classmethod
    def normalise_message_row(
        cls,
        msg: Dict[str, Any],
        *,
        index: Optional[int] = None,
        stamp_created_at: bool = False,
    ) -> Dict[str, Any]:
        """Complete and validate a ``case_messages`` row IN PLACE.

        One rule: **stamp only what you witnessed.** A writer supplies a value
        only when its own call is the event that produced it; anything else it
        was not told, it refuses rather than invents.

        - ``message_id`` is minted when absent. It is opaque and synthetic on
          every path (the turn path mints ``msg_<uuid4 hex[:12]>`` itself), so
          inventing it asserts nothing that could be wrong. It is written back
          because it is the upsert's ``ON CONFLICT`` target: a caller list that
          kept no id would make the next save mint a second one and INSERT a
          duplicate rather than conflict onto the row.
        - ``created_at`` is **canonicalised, never guessed**, unless
          ``stamp_created_at`` says this call IS the creation event.
          ``add_message`` writes one row at the moment it is called, so "now"
          there is the fact — the same answer the column's own server default
          gives. ``save(case)`` replays a list assembled at moments the
          repository never saw; "now" there is a guess, and the guess was
          measured placing a row appended FIRST after a row appended SECOND.
          This is not the two writers disagreeing: it is the same rule
          answering differently because they witness different things. Do not
          "fix" it by making the aggregate save stamp — the inversion returns.
        - ``turn_number`` is never invented by either writer. It used to
          default to ``0`` in ``add_message`` and to the row's INDEX IN THE
          LIST in the aggregate save, so one turnless dict became turn 0 or
          turn N depending on which writer took it — and the index is a
          fabrication that ``ix_case_messages_case_turn`` and every
          conversation anchor then key on.
        - ``content`` is checked here so a blank one is named, rather than
          arriving as an opaque ``CHECK constraint failed`` that rolls back the
          whole aggregate save — the case row, its evidence and its hypotheses
          with it.

        ``timestamp`` is an accepted alias for ``created_at``; it is resolved
        here so every writer and backend honours it identically. It used to be
        read only by the PostgreSQL ``add_message``.
        """
        where = f"messages[{index}]" if index is not None else "message"

        if not msg.get("message_id"):
            msg["message_id"] = f"msg_{uuid4().hex[: cls._MESSAGE_ID_HEX]}"
        ident = f"{where} ({msg['message_id']})"

        if not msg.get("created_at") and msg.get("timestamp"):
            msg["created_at"] = msg["timestamp"]
        if not msg.get("created_at"):
            if not stamp_created_at:
                raise ValueError(
                    f"{ident}: no created_at. The aggregate save cannot know "
                    "when a message was created and will not guess — a guessed "
                    "stamp reorders the transcript. Set created_at when the "
                    "message is appended."
                )
            msg["created_at"] = datetime.now(timezone.utc).isoformat()
        try:
            msg["created_at"] = cls._canonical_created_at(msg["created_at"])
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"{ident}: created_at {msg['created_at']!r} is not a datetime "
                f"or an ISO-8601 string ({exc})"
            ) from exc

        if msg.get("turn_number") is None:
            raise ValueError(
                f"{ident}: no turn_number. The repository does not know which "
                "turn a message belongs to; its position in the list is not "
                "the turn."
            )

        if not str(msg.get("content") or "").strip():
            raise ValueError(
                f"{ident}: content is blank. case_messages requires non-blank "
                "content, and letting it reach the CHECK constraint aborts the "
                "entire aggregate save."
            )

        return msg

    #: The fields ``save`` stamps on the case object before it commits. A save
    #: that fails puts them back (``restore_save_stamps``), so the object is
    #: what it was before the call and a re-save of it is not refused as stale
    #: over a version the database never took. Restored by reference, which is
    #: sound because every stamp assigns a new value and edits none in place
    #: (the offer record is frozen). Left as stamped, on purpose: the
    #: message rows ``normalise_message_row`` completes (ids and timestamps a
    #: re-save reuses, see ``ICaseRepository.save``) and the turn-sequence
    #: repair ``reconcile_turn_sequence`` makes, both idempotent.
    SAVE_STAMPED_FIELDS = (
        "version",
        "updated_at",
        "last_activity_at",
        "disposition_eligibility",
        "offer_record",
    )

    @classmethod
    def save_stamps(cls, case: Case) -> Dict[str, Any]:
        """The values ``save`` is about to overwrite on ``case``."""
        return {name: getattr(case, name) for name in cls.SAVE_STAMPED_FIELDS}

    @staticmethod
    def prepare_for_save(case: Case) -> None:
        """The save chokepoint's derivations, one place for every repository
        (pattern P3): the offer record's lapse rule (``offers.lapse_offers``),
        then the projection's ``disposition_eligibility``
        (``offer_projection.project_offers``), each assigned to the case. So a
        write outside the engine (a REST edit or close) lapses what it moved,
        and the published eligibility always describes the record being
        stored.

        It first refuses the save of a case that is being deleted or archived
        (``Case.require_unmarked``), once for every repository. That is the full
        save only: ``save_progress`` and the unversioned writes (metadata,
        activity, reports) are refused by their callers."""
        from faultmaven.core.investigation.offer_projection import project_offers
        from faultmaven.core.investigation.offers import lapse_offers

        case.require_unmarked()
        case.offer_record = lapse_offers(case)
        case.disposition_eligibility = project_offers(case).disposition_eligibility

    @staticmethod
    def restore_save_stamps(case: Case, stamps: Dict[str, Any]) -> None:
        """Put back what ``save_stamps`` read: the save did not commit."""
        for name, value in stamps.items():
            object.__setattr__(case, name, value)

    @staticmethod
    def check_turn_rows(
        case: Case,
        reports: Sequence["CaseReport"],
        receipt: Optional[TurnReceipt] = None,
    ) -> None:
        """Refuse a report or receipt that belongs to another case.

        ``save(case, reports=..., receipt=...)`` commits these rows with
        ``case`` and derives their enterprise from it, so a row naming another
        case is a caller defect, refused before anything is written.
        """
        rows = [*reports, *([receipt] if receipt is not None else [])]
        strays = [row.case_id for row in rows if row.case_id != case.case_id]
        if strays:
            raise ValueError(
                f"save({case.case_id}) was handed rows for other cases: "
                f"{sorted(set(strays))}"
            )

    @abstractmethod
    async def save(
        self,
        case: Case,
        *,
        reports: Sequence["CaseReport"] = (),
        receipt: Optional[TurnReceipt] = None,
    ) -> Case:
        """
        Save case to persistence layer.

        Args:
            case: Case domain object
            reports: Report rows to write in the same transaction as the case
            receipt: The keyed turn's receipt, written in the same transaction
                (#1888)

        Returns:
            Saved case (may have updated timestamps)

        Raises:
            StaleCaseException: The case changed since it was read. Nothing,
                rows included, is written.
            RepositoryException: If save fails. Nothing is written.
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
        """The receipt a committed keyed turn left, or ``None`` (#1888)."""
        pass

    @abstractmethod
    async def get(self, case_id: str) -> Optional[Case]:
        """
        Retrieve case by ID.

        Args:
            case_id: Case identifier

        Returns:
            Case if found, None otherwise

        Raises:
            RepositoryException: If retrieval fails
        """
        pass

    @abstractmethod
    async def list_all_case_ids(self) -> List[str]:
        """
        Return the id of every case row, regardless of state or owner.

        The reference set for the orphaned-collection sweep (case_cleanup):
        a ChromaDB case collection is orphaned only when NO case row exists
        for it at all — terminal/archived cases still count, so the sweep
        never deletes vector data for a case that merely closed. Deliberately
        unfiltered; under the multi-tenant provider a complete (cross-tenant)
        result requires the maintenance DB role, which the jobs runner
        enforces (an RLS-scoped role returns a partial set).

        Returns:
            List of case ids (unordered).

        Raises:
            RepositoryException: If the query fails
        """
        pass

    @abstractmethod
    async def list_all_storage_refs(self) -> Set[str]:
        """
        Return every non-null ``uploaded_files.storage_ref`` value.

        The AUTHORITY the orphan-file sweep (storage_cleanup) consults before
        deleting a stored object: an object named by any row here is live,
        whatever its storage sidecar happens to say. The sidecar is a cache of
        this state written once at upload and never revisited, so a sweep that
        decides from the sidecar alone deletes files a case still references
        whenever the cache is stale in that direction (issue #1232).

        Deliberately unfiltered by case state or owner — a terminal case still
        references its evidence. Under the multi-tenant provider a complete
        (cross-tenant) result requires the maintenance DB role, which the jobs
        runner enforces for cross_tenant jobs: ``uploaded_files`` is RLS-tenanted
        and fail-closed, so an unbound app-role session returns ZERO rows, which
        for a delete-deciding sweep reads as "nothing is referenced".

        Returned as a set because the only supported use is membership testing
        against a sweep candidate; ``storage_ref`` carries no index, so callers
        must not turn this into N point lookups.

        Returns:
            Set of storage refs (nulls dropped).

        Raises:
            RepositoryException: If the query fails
        """
        pass

    @abstractmethod
    async def list(
        self,
        user_id: Optional[str] = None,
        enterprise_id: Optional[str] = None,
        state: Optional[CaseState] = None,
        limit: int = 50,
        offset: int = 0,
        source: Optional[str] = None,
        shared_case_ids: Optional[List[str]] = None,
        restrict_case_ids: Optional[List[str]] = None,
        include_empty: bool = True,
        created_after: Optional[datetime] = None,
        created_before: Optional[datetime] = None,
        driven_only: bool = False,
        include_archived: bool = False,
    ) -> tuple[List[Case], int]:
        """
        List cases with optional filters.

        Args:
            user_id: Filter by user
            enterprise_id: Retained for interface symmetry; does NOT scope
                reads (single-tenant standalone; multi-tenant isolation is
                PostgreSQL RLS keyed on the enterprise, ADR-010/ADR-017)
            state: Filter by state
            limit: Maximum results
            offset: Pagination offset
            source: Filter by originating surface (``copilot``/``slack``/
                ``api``), applied in the same WHERE clause as the count. A
                FALSY value means no filter: implementations test
                ``if source:``, so ``None`` and ``""`` both answer unfiltered.
                See ``ICaseRepository.list`` for why that is a contract rather
                than a spelling.
            include_empty: When False, exclude empty cases (current_turn == 0)
                via the query WHERE clause so the predicate constrains both the
                returned page and the total count.
            shared_case_ids: Case ids the requester can read via a team share
                (ADR-013 §D4). Widens the owner-only scope to
                ``owned ∪ shared-to-my-teams``; empty leaves owner-only.
            restrict_case_ids: Filter-by-team facet — narrows the result to one
                team's shared case ids (the caller resolves/authorizes the team).
                ``None`` = no facet; a non-``None`` empty list matches nothing.
            created_after: INCLUSIVE lower bound on ``created_at``, applied in
                the query for the same reason ``include_empty`` is.
            created_before: EXCLUSIVE upper bound on ``created_at``. The window
                is ``[created_after, created_before)``; see created_bounds.py
                for why the upper end is half-open.
            driven_only: ``access=write`` (ADR-020 D8) — only the cases whose
                effective driver is ``user_id``, ANDed with the read scope.
            include_archived: Keep archived cases, which are otherwise left out
                (the operator's list).

        Returns:
            Tuple of (cases, total_count)

        Raises:
            RepositoryException: If query fails
        """
        pass

    @abstractmethod
    async def count_user_cases_on_date(self, user_id: str, date: Any) -> int:
        """
        Count cases created by a user on a specific date.

        Args:
            user_id: User identifier
            date: Date to count cases for (date object or YYYY-MM-DD string)

        Returns:
            Number of cases created on that date

        Raises:
            RepositoryException: If query fails
        """
        pass

    @abstractmethod
    async def list_marked_case_ids(self, enterprise_id: str) -> Set[str]:
        """See ``ICaseRepository.list_marked_case_ids``."""
        pass

    @abstractmethod
    async def mark_deleting(self, case_id: str) -> None:
        """See ``ICaseRepository.mark_deleting``."""
        pass

    @abstractmethod
    async def delete(
        self,
        case_id: str,
        *,
        deletion: CaseDeletion,
        before_commit: Optional[BeforeCommit] = None,
    ) -> bool:
        """Delete the case row with its share rows and its ``case_deleted``
        audit row, one transaction (#1016). See ``ICaseRepository.delete``."""
        pass

    @abstractmethod
    async def upsert_case_entities(
        self,
        case_id: str,
        evidence_id: str,
        entities: List[CaseEntity],
    ) -> None:
        """Replace this evidence's entity rows with *entities*.

        Phase 4 — no production caller: intake entity extraction was
        removed (#2644), and the registry is retired by ruling (#1708).
        Semantics: delete all existing ``case_entities`` rows for
        ``(case_id, evidence_id)``, then insert the new list. This "replace per evidence" contract keeps
        re-extraction (Phase 1.5) and alt-extractor retries (Phase 2)
        idempotent — stale entity observations from a previous
        extraction don't linger.

        When ``entities`` is empty, the delete fires but nothing is
        inserted — correct for timeless evidence or evidence where
        no entity-bearing content was present.

        Args:
            case_id: Case that owns the evidence.
            evidence_id: Evidence being (re-)indexed.
            entities: New row set. Every entry's ``case_id`` and
                ``evidence_id`` must match the method arguments;
                implementations may trust the caller.

        Raises:
            RepositoryException: If the write fails.
        """
        pass

    @abstractmethod
    async def find_entity(
        self,
        case_id: str,
        entity_value: str,
        entity_type: Optional[EntityType] = None,
    ) -> List[CaseEntity]:
        """Return registry rows matching ``entity_value`` in the case.

        Phase 4 — primary case-level lookup. Exact-value match on
        ``entity_value`` (case-sensitive). When ``entity_type`` is
        provided, restricts to that type; else returns hits across all
        types (an IP and a hostname with the same string, for example,
        would both surface — rare but possible).

        Returns:
            Zero or more ``CaseEntity`` rows, ordered by
            ``mention_count`` descending so the most-mentioned
            instances come first.

        Raises:
            RepositoryException: If the query fails.
        """
        pass

    @abstractmethod
    async def list_top_entities(
        self,
        case_id: str,
        entity_type: EntityType,
        limit: int = 10,
    ) -> List[CaseEntity]:
        """Return the top-N entities of a given type in the case.

        Phase 4 — aggregation query used by the context builder's
        entity-highlights block and by ops dashboards. Aggregation
        key is ``entity_value``; rows are combined across evidence by
        summing ``mention_count``. The rows returned are representative
        samples (one per aggregated entity) sorted by total mentions
        desc.

        Args:
            case_id: Case to query within.
            entity_type: Required — aggregating across types is
                semantically unclear (an IP's count plus a PID's count
                is meaningless). Callers that want "all entities"
                should iterate the enum and combine client-side.
            limit: Max number of distinct entities to return.

        Returns:
            List of ``CaseEntity`` rows, one per distinct
            ``entity_value``, ordered by aggregated mention count
            descending.

        Raises:
            RepositoryException: If the query fails.
        """
        pass

    @abstractmethod
    async def search(
        self,
        query: str,
        user_id: Optional[str] = None,
        enterprise_id: Optional[str] = None,
        state: Optional[CaseState] = None,
        limit: int = 20,
        shared_case_ids: Optional[List[str]] = None,
        restrict_case_ids: Optional[List[str]] = None,
        driven_only: bool = False,
    ) -> tuple[List[Case], int]:
        """
        Search cases by text query.

        Args:
            query: Search query
            user_id: Filter by user
            enterprise_id: Retained for interface symmetry; does NOT scope
                reads (single-tenant standalone; multi-tenant isolation is
                PostgreSQL RLS keyed on the enterprise, ADR-010/ADR-017)
            state: Narrow to one lifecycle state. Applied in the same WHERE
                clause as the text predicate, never after ``limit``: search
                limits in SQL, so a state applied afterwards would answer
                "no matching cases" whenever the limit was filled by rows in
                other states.
            limit: Maximum results
            shared_case_ids: Case ids the requester can read via a team share
                (ADR-013 §D4). Widens the owner-only scope to
                ``owned ∪ shared-to-my-teams``; empty leaves owner-only.

        Returns:
            Tuple of (cases, total_count)

        Raises:
            RepositoryException: If search fails
        """
        pass

    @abstractmethod
    async def add_message(self, case_id: str, message_dict: dict) -> bool:
        """
        Add a message to a case.

        Implementation note: Storage backends may handle this differently:
        - Redis: Store messages separately in a list
        - PostgreSQL: Messages stored as JSONB array in case record
        - In-Memory: Messages stored in Case.messages list

        Args:
            case_id: Case identifier
            message_dict: Message data as dictionary

        Returns:
            True if message was added successfully

        Raises:
            RepositoryException: If add fails
        """
        pass

    @abstractmethod
    async def get_messages(
        self, case_id: str, limit: int = 50, offset: int = 0
    ) -> List[dict]:
        """
        Get messages for a case with pagination.

        Args:
            case_id: Case identifier
            limit: Maximum messages to return
            offset: Pagination offset

        Returns:
            List of message dictionaries

        Raises:
            RepositoryException: If retrieval fails
        """
        pass

    @abstractmethod
    async def update_activity_timestamp(self, case_id: str) -> bool:
        """
        Update case last_activity_at timestamp.

        Implementation note: Efficient implementations should update
        only the timestamp field, not reload the entire case.

        Args:
            case_id: Case identifier

        Returns:
            True if updated successfully

        Raises:
            RepositoryException: If update fails
        """
        pass

    @abstractmethod
    async def save_progress(self, case: Case) -> Case:
        """Versioned write of ``case.progress`` alone, keeping ``updated_at``
        (see ``ICaseRepository.save_progress``)."""
        pass

    @abstractmethod
    async def update_metadata_fields(
        self,
        case_id: str,
        *,
        title: str | None = None,
        description: str | None = None,
        outcome: "CaseOutcome | None" = None,
        expected_version: int | None = None,
    ) -> bool:
        """
        Scoped UPDATE of cosmetic metadata fields — does NOT bump version.

        ``title`` and ``description`` are user-facing labels, not part of
        the investigation state machine. Writing them through the
        versioned ``save(case)`` path would stale-conflict any concurrent
        turn save (an in-flight LLM tool loop can hold the case in memory
        for tens of seconds).

        Pass only the fields to change; ``None`` means "leave as-is".

        Status, closure_reason, and other investigation-state fields
        still go through ``save`` so OCC protects them.

        Returns:
            True if a row was updated.

        Raises:
            RepositoryException: If the update fails.
        """
        pass

    @abstractmethod
    async def update_evidence_vectorized(
        self, case_id: str, evidence_id: str, vectorized: bool
    ) -> bool:
        """
        Update the `vectorized` flag on a single evidence row.

        Scoped single-field update — does NOT rewrite the case aggregate.
        Safe to call from background tasks holding a stale Case snapshot,
        since it touches only the one column on the one row.

        Args:
            case_id: Case the evidence belongs to (used for authorisation/scoping).
            evidence_id: Evidence row to update.
            vectorized: New value for the flag.

        Returns:
            True if a row was updated, False if no such evidence existed.

        Raises:
            RepositoryException: If the update fails.
        """
        pass

    @abstractmethod
    async def delete_evidence(self, case_id: str, evidence_id: str) -> bool:
        """
        Delete a single evidence row.

        The aggregate `save(case)` does NOT remove these rows — its upserts are
        purely additive — so targeted removal must be explicit. This is that
        path (deleting the whole case also removes them, via ON DELETE CASCADE)
        via `_upsert_evidence`. Prefer this method for intentional removals —
        it states intent clearly and does not require a case-aggregate save.

        Args:
            case_id: Case the evidence belongs to.
            evidence_id: Evidence row to remove.

        Returns:
            True if a row was removed, False if no such evidence existed.

        Raises:
            RepositoryException: If the delete fails.
        """
        pass

    @abstractmethod
    async def delete_uploaded_file(self, case_id: str, file_id: str) -> bool:
        """
        Delete a single uploaded_file row.

        The aggregate `save(case)` does NOT remove these rows — its upserts are
        purely additive — so targeted removal must be explicit. This is that
        path (deleting the whole case also removes them, via ON DELETE CASCADE)
        via `_upsert_uploaded_files`. Prefer this method for intentional removals.

        Args:
            case_id: Case the file belongs to.
            file_id: Uploaded file row to remove.

        Returns:
            True if a row was removed, False if no such file existed.

        Raises:
            RepositoryException: If the delete fails.
        """
        pass

    @abstractmethod
    async def get_analytics(self, case_id: str) -> Dict[str, Any]:
        """
        Compute analytics for a case.

        Implementation note: Can compute on-the-fly or from cached data.

        Args:
            case_id: Case identifier

        Returns:
            Dictionary with analytics data

        Raises:
            RepositoryException: If computation fails
        """
        pass

    @abstractmethod
    async def add_report(self, report: "CaseReport") -> "CaseReport":
        """
        Save report to persistence layer.

        Args:
            report: CaseReport domain object

        Returns:
            Saved report (may have updated timestamps)

        Raises:
            RepositoryException: If save fails
        """
        pass

    @abstractmethod
    async def get_report(self, report_id: str) -> Optional["CaseReport"]:
        """
        Retrieve a report by ID.

        Args:
            report_id: Report identifier (UUID)

        Returns:
            CaseReport if found, None otherwise

        Raises:
            RepositoryException: If retrieval fails
        """
        pass

    @abstractmethod
    async def get_reports(
        self,
        case_id: str,
        report_type: Optional["ReportType"] = None,
        include_history: bool = False,
        only_current: bool = False,
    ) -> List["CaseReport"]:
        """
        Get reports for a case with optional filtering.

        Args:
            case_id: Case identifier
            report_type: Optional filter by report type
            include_history: If True, return all versions; if False, only current
            only_current: If True, return only is_current=True reports

        Returns:
            List of CaseReport objects

        Raises:
            RepositoryException: If query fails
        """
        pass

    @abstractmethod
    async def count_reports(
        self,
        case_id: str,
        report_type: Optional["ReportType"] = None,
    ) -> int:
        """
        Count persisted reports for a case, optionally filtered by type.

        Counts ALL rows (every regeneration adds a new row), not just the
        current one — this is the metric the regeneration cap enforces.

        Args:
            case_id: Case identifier
            report_type: Optional filter by report type

        Returns:
            Total number of report rows matching the filter

        Raises:
            RepositoryException: If query fails
        """
        pass

    @abstractmethod
    async def update_report(self, report: "CaseReport") -> "CaseReport":
        """
        Update an existing report.

        Args:
            report: CaseReport with updated fields

        Returns:
            Updated report

        Raises:
            RepositoryException: If update fails
        """
        pass

    @abstractmethod
    async def delete_report(self, report_id: str) -> bool:
        """
        Delete a report by ID.

        Args:
            report_id: Report identifier (UUID)

        Returns:
            True if deleted, False if not found

        Raises:
            RepositoryException: If deletion fails
        """
        pass

    @abstractmethod
    async def reassign_driver(
        self,
        case_id: str,
        *,
        driver_id: Optional[str],
        expected_version: int,
        change: CaseDriverChange,
    ) -> Optional[int]:
        """Versioned change of the stored driver plus its audit row, one
        transaction (ADR-020 D4). See ``ICaseRepository.reassign_driver``."""
        pass

    @abstractmethod
    async def update_runbook_use(
        self,
        case_id: str,
        *,
        driver_id: str,
        use_runbooks: bool,
        use_builtin_runbooks: bool,
    ) -> bool:
        """The case's runbook switches alone, unversioned. See
        ``ICaseRepository.update_runbook_use``."""
        pass

    @abstractmethod
    async def release_driver(
        self, case_id: str, *, driver_id: str, change: CaseDriverChange
    ) -> bool:
        """Hand the case back to its creator iff ``driver_id`` drives it by
        assignment (ADR-020 D3). See ``ICaseRepository.release_driver``."""
        pass

    @abstractmethod
    async def list_cases_driven_by(self, user_id: str) -> List[DrivenCase]:
        """Every case ``user_id`` drives by assignment (ADR-020 D3)."""
        pass

    @abstractmethod
    async def count_cases_created_by(self, user_id: str) -> int:
        """How many cases ``user_id`` created (#1923). See
        ``ICaseRepository.count_cases_created_by``."""
        pass

    async def begin_transaction(self):
        """
        Begin a transaction context (optional feature).

        Default implementation is a no-op context manager.
        Databases that support transactions can override this.

        Returns:
            Context manager for transaction
        """
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def noop_transaction():
            yield

        return noop_transaction()


# ============================================================
# In-Memory Implementation (for Testing)
# ============================================================


class InMemoryCaseRepository(CaseRepository):
    """
    In-memory case repository for testing and development.

    Data stored in dictionary, not persistent across restarts.
    """

    def __init__(self):
        """Initialize empty in-memory store."""
        self._cases: Dict[str, Case] = {}
        self._reports: Dict[str, "CaseReport"] = {}  # report_id -> CaseReport
        # (enterprise_id, case_id, author_id, idempotency_key) -> TurnReceipt:
        # the table's unique key.
        self._receipts: Dict[tuple[str, str, str, str], TurnReceipt] = {}
        # Phase 4 — case entity registry. Keyed by (case_id, evidence_id)
        # for O(1) delete-before-insert on re-extraction, with the
        # composite (case, type, value, evidence) tuple preserved
        # inside each row.
        self._case_entities: Dict[tuple[str, str], List[CaseEntity]] = {}
        # The ``case_driver_changed`` audit rows the SQL repositories write
        # with each driver change (ADR-020 D4), in write order.
        self.driver_changes: List[CaseDriverChange] = []
        # The ``case_deleted`` audit rows, likewise (#1016).
        self.deletions: List[CaseDeletion] = []

    async def save(
        self,
        case: Case,
        *,
        reports: Sequence["CaseReport"] = (),
        receipt: Optional[TurnReceipt] = None,
    ) -> Case:
        """Save case to memory with optimistic concurrency control.

        Upholds the same OCC contract as the SQL-backed repositories so
        unit tests using the in-memory implementation actually exercise
        the concurrency guarantees the rest of the code depends on.

        - New case (no prior write): stored with version = 1.
        - Existing case, `case.version` matches the stored version:
          version is bumped and the case is stored.
        - Existing case, version mismatch: raises StaleCaseException.

        ``reports`` and ``receipt`` are stored with the case or not at all:
        every check that can refuse the save runs before anything is stored
        (#1882, #1888), the receipt's unique key included.
        """
        self.check_turn_rows(case, reports, receipt)
        stamps = self.save_stamps(case)
        from faultmaven.modules.case.exceptions import StaleCaseException

        # Update timestamp
        case.updated_at = datetime.now(case.updated_at.tzinfo)

        # Self-heal any turn-sequence anomaly before storing, matching the
        # SQL-backed repositories so the in-memory path can't wedge or drift.
        case.reconcile_turn_sequence()

        # Same reason, same shape: the SQL-backed repositories complete an
        # incomplete message row on the way to the table (#1418), and a caller
        # that reads ``msg["message_id"]`` back after ``save`` must not get a
        # KeyError on whichever backend a test happens to use. Without this the
        # fix for two writers disagreeing would simply reappear one tier up,
        # between two repositories.
        for _msg in case.messages:
            self.normalise_message_row(_msg)

        existing = self._cases.get(case.case_id)
        receipt_key = (
            None
            if receipt is None
            else (
                case.enterprise_id,
                case.case_id,
                receipt.author_id,
                receipt.idempotency_key,
            )
        )
        try:
            if existing is None and case.is_persisted:
                # The SQL repositories' refusal: a stored case that is gone was
                # deleted, and a save must not bring it back (#1016).
                raise StaleCaseException(
                    case_id=case.case_id,
                    expected_version=case.version,
                    actual_version=0,
                )
            if existing is not None and existing.version != case.version:
                raise StaleCaseException(
                    case_id=case.case_id,
                    expected_version=case.version,
                    actual_version=existing.version,
                )
            if receipt_key is not None and receipt_key in self._receipts:
                # The SQL repositories' unique-key violation, refused before
                # anything is stored, as theirs rolls the whole save back.
                raise TurnReceiptExistsError(case.case_id, receipt.idempotency_key)
            # P3 chokepoint, the same one the SQL-backed repositories call, so
            # every test on the in-memory repo exercises it too.
            self.prepare_for_save(case)
        except Exception:
            self.restore_save_stamps(case, stamps)
            raise
        case.version = 1 if existing is None else case.version + 1
        if existing is not None:
            # The stored driver is authoritative, as the SQL repositories'
            # UPDATE never writes ``driver_id`` (ADR-020): its one writer is
            # ``reassign_driver`` / ``release_driver``. Likewise the archive's
            # mark and its undo, and the runbook switches, which no save writes.
            case.driver_id = existing.driver_id
            case.archived_at = existing.archived_at
            case.archive_undone_at = existing.archive_undone_at
            case.use_runbooks = existing.use_runbooks
            case.use_builtin_runbooks = existing.use_builtin_runbooks

        case.mark_persisted()
        self._cases[case.case_id] = case
        for report in reports:
            self._store_report(report)
        if receipt_key is not None:
            self._receipts[receipt_key] = receipt
        return case

    async def get_turn_receipt(
        self,
        *,
        enterprise_id: str,
        case_id: str,
        author_id: str,
        idempotency_key: str,
    ) -> Optional[TurnReceipt]:
        """The receipt stored under the table's unique key, or ``None``."""
        return self._receipts.get((enterprise_id, case_id, author_id, idempotency_key))

    async def save_progress(self, case: Case) -> Case:
        """The SQL repositories' versioned progress write: the stored case
        takes ``case.progress`` and a bumped version, nothing else."""
        from faultmaven.modules.case.exceptions import StaleCaseException

        existing = self._cases.get(case.case_id)
        if existing is None or existing.version != case.version:
            raise StaleCaseException(
                case_id=case.case_id,
                expected_version=case.version,
                actual_version=0 if existing is None else existing.version,
            )
        existing.progress = case.progress.model_copy(deep=True)
        existing.version = case.version = case.version + 1
        return case

    def _store_driver(self, case: Case, driver_id: Optional[str]) -> None:
        """Store a COPY carrying the new driver and the bumped version, so a
        holder of the old object (an in-flight turn) gets the version conflict
        on its next save, exactly as against the SQL repositories."""
        self._cases[case.case_id] = case.model_copy(
            update={"driver_id": driver_id, "version": case.version + 1}
        )

    async def update_runbook_use(
        self,
        case_id: str,
        *,
        driver_id: str,
        use_runbooks: bool,
        use_builtin_runbooks: bool,
    ) -> bool:
        """The SQL repositories' narrow write, on a stored COPY: a turn holding
        the old object keeps what it loaded."""
        case = self._cases.get(case_id)
        if (
            case is None
            or case.effective_driver_id != driver_id
            or case.is_terminal
            or case.deleting_since
            or case.archived_at
        ):
            return False
        self._cases[case_id] = case.model_copy(
            update={
                "use_runbooks": use_runbooks,
                "use_builtin_runbooks": use_builtin_runbooks,
            }
        )
        return True

    async def reassign_driver(
        self,
        case_id: str,
        *,
        driver_id: Optional[str],
        expected_version: int,
        change: CaseDriverChange,
    ) -> Optional[int]:
        """Versioned change of the stored driver plus its audit row."""
        case = self._cases.get(case_id)
        if case is None or case.version != expected_version:
            return None
        self._store_driver(case, driver_id)
        self.driver_changes.append(change)
        return self._cases[case_id].version

    async def release_driver(
        self, case_id: str, *, driver_id: str, change: CaseDriverChange
    ) -> bool:
        """Hand the case back to its creator iff ``driver_id`` drives it."""
        case = self._cases.get(case_id)
        if case is None or case.driver_id != driver_id or case.deleting_since:
            return False
        self._store_driver(case, None)
        self.driver_changes.append(change)
        return True

    async def list_cases_driven_by(self, user_id: str) -> List[DrivenCase]:
        """Every case ``user_id`` drives by assignment."""
        return [
            DrivenCase(
                case_id=case.case_id,
                enterprise_id=case.enterprise_id,
                creator_id=case.user_id,
                driver_id=case.driver_id,
            )
            for case in sorted(self._cases.values(), key=lambda c: c.case_id)
            if case.driver_id and case.driver_id == user_id and not case.deleting_since
        ]

    async def count_cases_created_by(self, user_id: str) -> int:
        """How many cases ``user_id`` created."""
        return sum(1 for case in self._cases.values() if case.user_id == user_id)

    async def get(self, case_id: str) -> Optional[Case]:
        """Get case from memory.

        Returns the stored object by reference (no deserialization round-trip),
        so we do NOT reconcile here — that would mutate the shared in-flight
        object on a read. save() already heals before storing, and the in-memory
        store is ephemeral (no pre-fix wedged cases to repair on load), so the
        stored object is always consecutive.
        """
        return self._cases.get(case_id)

    async def list_all_case_ids(self) -> List[str]:
        """Every stored case id, regardless of state (see CaseRepository)."""
        return list(self._cases.keys())

    async def list_all_storage_refs(self) -> Set[str]:
        """Every stored file's storage_ref, any case (see CaseRepository)."""
        return {
            uploaded_file.storage_ref
            for case in self._cases.values()
            for uploaded_file in (getattr(case, "uploaded_files", None) or [])
            if getattr(uploaded_file, "storage_ref", None)
        }

    async def list(
        self,
        user_id: Optional[str] = None,
        enterprise_id: Optional[str] = None,
        state: Optional[CaseState] = None,
        limit: int = 50,
        offset: int = 0,
        source: Optional[str] = None,
        shared_case_ids: Optional[List[str]] = None,
        restrict_case_ids: Optional[List[str]] = None,
        include_empty: bool = True,
        created_after: Optional[datetime] = None,
        created_before: Optional[datetime] = None,
        driven_only: bool = False,
        include_archived: bool = False,
    ) -> tuple[List[Case], int]:
        """List cases with filters."""
        # Filter cases
        filtered = [
            c
            for c in self._cases.values()
            if not c.deleting_since and (include_archived or not c.archived_at)
        ]

        if user_id:
            # owned ∪ shared-to-my-teams (ADR-013 §D4). Empty shared set leaves
            # the owner-only filter unchanged (behavior-neutral until U10).
            shared = set(shared_case_ids or ())
            filtered = [
                c for c in filtered if c.user_id == user_id or c.case_id in shared
            ]

        # access=write (ADR-020 D8): the effective driver is the caller,
        # narrowing the read scope above; nobody drives for no caller.
        if driven_only:
            filtered = [
                c for c in filtered if user_id and c.effective_driver_id == user_id
            ]

        # Filter-by-team facet: narrow to an explicit case-id allowlist (one
        # team's shares). None = no facet; empty = match nothing (mirrors SQL).
        if restrict_case_ids is not None:
            restrict = set(restrict_case_ids)
            filtered = [c for c in filtered if c.case_id in restrict]

        # No tenant filter: standalone is single-tenant; multi-tenant isolation
        # is PostgreSQL RLS keyed on the enterprise (ADR-010/ADR-017). The
        # enterprise_id param is retained for interface symmetry.

        if state:
            filtered = [c for c in filtered if c.state == state]

        # Originating surface (copilot / slack / ...), applied here rather than
        # after the slice for the same reason as every predicate around it: the
        # count and the returned page must describe the same set (#1409).
        #
        # `if source:` — not `is not None` — is the CONTRACT, stated on
        # `ICaseRepository.list` and matched by the SQL repositories: a falsy
        # `source` means no filter. Do not tighten this to `is not None`
        # without changing the contract and the other three implementations
        # first; see #1424 for what one repository disagreeing costs.
        if source:
            filtered = [c for c in filtered if c.source == source]

        # Exclude empty cases (current_turn == 0) when requested, BEFORE the
        # total count is computed so the count and the returned page agree
        # (mirrors the SQL WHERE-clause predicate in the DB repositories).
        if not include_empty:
            filtered = [c for c in filtered if c.current_turn > 0]

        # Creation-date window `[created_after, created_before)`, applied before
        # the count for the same reason as include_empty above.
        #
        # BOTH SIDES go through `to_utc`, not just the bound. `Case`'s own
        # `validate_timestamp_ordering` already refuses a naive `created_at`, so
        # this is defence in depth rather than the guard — but it is cheap, and
        # a repository's comparison should not depend on a validator three
        # modules away staying where it is. Without it, `aware >= naive` raises
        # TypeError, and this method (unlike the SQL repositories) wraps
        # nothing, so it would surface at CaseService.list_user_cases' blanket
        # `except Exception: return [], 0` as an empty window, not an error.
        after = to_utc(created_after)
        before = to_utc(created_before)
        if after is not None:
            filtered = [c for c in filtered if to_utc(c.created_at) >= after]
        if before is not None:
            filtered = [c for c in filtered if to_utc(c.created_at) < before]

        # Sort by last_activity_at descending
        filtered.sort(key=lambda c: c.last_activity_at, reverse=True)

        total_count = len(filtered)

        # Paginate
        paginated = filtered[offset : offset + limit]

        return paginated, total_count

    async def count_user_cases_on_date(self, user_id: str, date: Any) -> int:
        """Count cases for a user on a specific date in memory."""
        from datetime import date as date_type
        from datetime import datetime

        target_date = date
        if isinstance(target_date, str):
            try:
                target_date = datetime.strptime(target_date, "%Y-%m-%d").date()
            except ValueError:
                # Handle ISO format if needed, or fallback
                pass

        count = 0
        for case in self._cases.values():
            if case.user_id != user_id:
                continue

            # Ensure we compare dates properly
            case_date = (
                case.created_at.date()
                if isinstance(case.created_at, datetime)
                else case.created_at
            )

            if case_date == target_date:
                count += 1

        return count

    async def list_marked_case_ids(self, enterprise_id: str) -> Set[str]:
        return {
            c.case_id
            for c in self._cases.values()
            if c.enterprise_id == enterprise_id and c.deleting_since
        }

    async def mark_deleting(self, case_id: str) -> None:
        case = self._cases.get(case_id)
        if case is not None and case.deleting_since is None:
            case.deleting_since = datetime.now(timezone.utc)

    async def delete(
        self,
        case_id: str,
        *,
        deletion: CaseDeletion,
        before_commit: Optional[BeforeCommit] = None,
    ) -> bool:
        """Delete case from memory, and its receipts with it (the table's
        ``ON DELETE CASCADE``), recording the audit row."""
        if case_id in self._cases:
            if before_commit is not None:
                await before_commit(None)
            del self._cases[case_id]
            self._receipts = {
                key: receipt
                for key, receipt in self._receipts.items()
                if key[1] != case_id
            }
            self.deletions.append(deletion)
            return True
        return False

    async def upsert_case_entities(
        self,
        case_id: str,
        evidence_id: str,
        entities: List[CaseEntity],
    ) -> None:
        """Replace this evidence's entity rows — Phase 4 in-memory impl."""
        key = (case_id, evidence_id)
        if entities:
            self._case_entities[key] = list(entities)
        else:
            # Clear rather than store an empty list so list queries
            # don't see a residual entry.
            self._case_entities.pop(key, None)

    async def find_entity(
        self,
        case_id: str,
        entity_value: str,
        entity_type: Optional[EntityType] = None,
    ) -> List[CaseEntity]:
        """Phase 4 in-memory find — scans the in-memory dict."""
        matches: List[CaseEntity] = []
        for (cid, _), rows in self._case_entities.items():
            if cid != case_id:
                continue
            for row in rows:
                if row.entity_value != entity_value:
                    continue
                if entity_type is not None and row.entity_type != entity_type:
                    continue
                matches.append(row)
        # Highest mention_count first — matches SQL implementations.
        matches.sort(key=lambda r: r.mention_count, reverse=True)
        return matches

    async def list_top_entities(
        self,
        case_id: str,
        entity_type: EntityType,
        limit: int = 10,
    ) -> List[CaseEntity]:
        """Phase 4 in-memory aggregation.

        Sums mention_count across evidence per entity_value, returns
        one representative row per value (the one with the highest
        individual count) carrying the aggregated total in
        ``mention_count`` so the contract matches the SQL version.
        """
        aggregated: Dict[str, CaseEntity] = {}
        totals: Dict[str, int] = {}
        for (cid, _), rows in self._case_entities.items():
            if cid != case_id:
                continue
            for row in rows:
                if row.entity_type != entity_type:
                    continue
                totals[row.entity_value] = (
                    totals.get(row.entity_value, 0) + row.mention_count
                )
                existing = aggregated.get(row.entity_value)
                if existing is None or row.mention_count > existing.mention_count:
                    aggregated[row.entity_value] = row

        # Re-stamp each representative with its aggregated total.
        result = [
            r.model_copy(update={"mention_count": totals[r.entity_value]})
            for r in aggregated.values()
        ]
        result.sort(key=lambda r: r.mention_count, reverse=True)
        return result[:limit]

    async def search(
        self,
        query: str,
        user_id: Optional[str] = None,
        enterprise_id: Optional[str] = None,
        state: Optional[CaseState] = None,
        limit: int = 20,
        shared_case_ids: Optional[List[str]] = None,
        restrict_case_ids: Optional[List[str]] = None,
        driven_only: bool = False,
    ) -> tuple[List[Case], int]:
        """Search cases by text query (simple substring match)."""
        query_lower = query.lower()
        shared = set(shared_case_ids or ())
        restrict = None if restrict_case_ids is None else set(restrict_case_ids)

        # Filter cases
        filtered = []
        for case in self._cases.values():
            if case.deleting_since or case.archived_at:
                continue
            # Search in title and description
            if (
                query_lower in case.title.lower()
                or query_lower in case.description.lower()
                or query_lower in case.case_id.lower()
            ):

                # Apply user filter: owned ∪ shared-to-my-teams (ADR-013 §D4).
                # Empty shared set leaves owner-only (behavior-neutral until U10).
                if user_id and case.user_id != user_id and case.case_id not in shared:
                    continue

                # access=write (ADR-020 D8): only what the caller drives.
                if driven_only and not (
                    user_id and case.effective_driver_id == user_id
                ):
                    continue

                # Filter-by-team facet: narrow to one team's shares.
                if restrict is not None and case.case_id not in restrict:
                    continue

                # Lifecycle state, in the same pass as every other predicate
                # and BEFORE the slice below — this loop is this repository's
                # WHERE clause, and `filtered` is what both `total_count` and
                # the limited page are taken from.
                if state is not None and case.state != state:
                    continue

                # No tenant filter: single-tenant standalone; multi-tenant
                # isolation is PostgreSQL RLS keyed on the enterprise
                # (ADR-010/ADR-017). enterprise_id param retained for symmetry.

                filtered.append(case)

        # Sort by relevance (simple: contains in title > contains in description)
        def relevance_score(case: Case) -> int:
            score = 0
            if query_lower in case.title.lower():
                score += 100
            if query_lower in case.description.lower():
                score += 10
            return score

        filtered.sort(key=relevance_score, reverse=True)

        total_count = len(filtered)

        # Limit results
        limited = filtered[:limit]

        return limited, total_count

    async def add_message(self, case_id: str, message_dict: dict) -> bool:
        """Add message to case in memory.

        Normalises exactly as the SQL backends' ``add_message`` does. Without
        it this double accepted a row they would reject — and worse, stored it
        incomplete, so the NEXT ``save()`` of that case raised on a row this
        method had already reported success for, wedging the case for any test
        that mixes the two writers.

        A COPY, for the same reason as the SQL ones: this appends a new row
        rather than conflicting onto an existing one, so nothing needs writing
        back, and stamping the caller's dict would carry the first call's id
        into a reused template.
        """
        from datetime import timezone

        case = self._cases.get(case_id)
        if not case:
            return False

        case.messages.append(
            self.normalise_message_row(dict(message_dict), stamp_created_at=True)
        )
        case.message_count += 1
        case.last_activity_at = datetime.now(timezone.utc)
        return True

    async def get_messages(
        self, case_id: str, limit: int = 50, offset: int = 0
    ) -> List[dict]:
        """Get messages from case in memory, in the readers' order (#1428).

        Sorted on a COPY: ``get`` hands back the stored object by reference
        and must not be mutated by a read, so the ordering lives here rather
        than at ``save``. Tied rows are unordered, as on every backend
        (``message_sort_key``).
        """
        case = self._cases.get(case_id)
        if not case:
            return []

        ordered = sorted(case.messages, key=self.message_sort_key)
        return ordered[offset : offset + limit]

    async def update_activity_timestamp(self, case_id: str) -> bool:
        """Update last activity timestamp in memory."""
        from datetime import timezone

        case = self._cases.get(case_id)
        if not case:
            return False

        case.last_activity_at = datetime.now(timezone.utc)
        return True

    async def update_metadata_fields(
        self,
        case_id: str,
        *,
        title: str | None = None,
        description: str | None = None,
        outcome: "CaseOutcome | None" = None,
        expected_version: int | None = None,
    ) -> bool:
        """In-memory scoped update of title/description (no version bump)."""
        case = self._cases.get(case_id)
        if not case:
            return False
        if title is None and description is None:
            return False
        if outcome is not None and case.version != expected_version:
            return False
        if title is not None:
            case.title = title
        if description is not None:
            case.description = description
        if outcome is not None:
            object.__setattr__(case.progress, "outcome", outcome)
        case.updated_at = datetime.now(timezone.utc)
        return True

    async def update_evidence_vectorized(
        self, case_id: str, evidence_id: str, vectorized: bool
    ) -> bool:
        """Flip `vectorized` on a single evidence row in memory."""
        case = self._cases.get(case_id)
        if not case:
            return False
        for ev in case.evidence or []:
            if getattr(ev, "evidence_id", None) == evidence_id:
                ev.vectorized = vectorized
                return True
        return False

    async def delete_evidence(self, case_id: str, evidence_id: str) -> bool:
        """Remove a single evidence row in memory."""
        case = self._cases.get(case_id)
        if not case or not case.evidence:
            return False
        before = len(case.evidence)
        case.evidence = [
            ev
            for ev in case.evidence
            if getattr(ev, "evidence_id", None) != evidence_id
        ]
        return len(case.evidence) < before

    async def delete_uploaded_file(self, case_id: str, file_id: str) -> bool:
        """Remove a single uploaded_file row in memory."""
        case = self._cases.get(case_id)
        if not case or not case.uploaded_files:
            return False
        before = len(case.uploaded_files)
        case.uploaded_files = [
            f for f in case.uploaded_files if getattr(f, "file_id", None) != file_id
        ]
        return len(case.uploaded_files) < before

    async def get_analytics(self, case_id: str) -> Dict[str, Any]:
        """Compute analytics for case in memory."""
        from faultmaven.utils.serialization import to_json_compatible

        case = self._cases.get(case_id)
        if not case:
            return {}

        analytics = {
            "case_id": case.case_id,
            "state": case.state.value,
            "created_at": to_json_compatible(case.created_at),
            "last_activity_at": to_json_compatible(case.last_activity_at),
            "message_count": case.message_count,
            "current_turn": case.current_turn,
            "turns_without_progress": case.turns_without_progress,
            "evidence_count": len(case.evidence),
            "hypothesis_count": len(case.hypotheses),
            "solution_count": len(case.solutions),
            "investigation_strategy": case.investigation_strategy.value,
            "has_working_conclusion": case.working_conclusion is not None,
            "has_root_cause": case.root_cause_conclusion is not None,
            "is_escalated": case.escalation_state is not None,
        }

        if case.resolved_at:
            analytics["resolved_at"] = to_json_compatible(case.resolved_at)
            duration = (case.resolved_at - case.created_at).total_seconds()
            analytics["resolution_time_seconds"] = duration

        return analytics

    async def add_report(self, report: "CaseReport") -> "CaseReport":
        """Add report to memory."""
        return self._store_report(report)

    def _store_report(self, report: "CaseReport") -> "CaseReport":
        """Store one report: the one copy of ``add_report``'s write, shared
        with ``save(case, reports=...)``."""
        # If this is marked as current, unmark other reports of the same type for this case
        if report.is_current:
            for existing_report in self._reports.values():
                if (
                    existing_report.case_id == report.case_id
                    and existing_report.report_type == report.report_type
                    and existing_report.report_id != report.report_id
                    and existing_report.is_current
                ):
                    existing_report.is_current = False

        # Set updated_at if not already set (for new reports, same as generated_at)
        if report.updated_at is None:
            report.updated_at = report.generated_at

        self._reports[report.report_id] = report

        return report

    async def get_report(self, report_id: str) -> Optional["CaseReport"]:
        """Get report from memory."""
        return self._reports.get(report_id)

    async def get_reports(
        self,
        case_id: str,
        report_type: Optional["ReportType"] = None,
        include_history: bool = False,
        only_current: bool = False,
    ) -> List["CaseReport"]:
        """Get reports for a case with optional filtering."""
        from faultmaven.modules.case.domain.owned_models.report import ReportType

        # Filter by case_id
        reports = [r for r in self._reports.values() if r.case_id == case_id]

        # Filter by report_type if specified
        if report_type:
            reports = [r for r in reports if r.report_type == report_type]

        # Filter by is_current if only_current is True
        if only_current:
            reports = [r for r in reports if r.is_current]
        elif not include_history:
            # If include_history is False, default to only current
            reports = [r for r in reports if r.is_current]

        # Sort by version descending
        reports.sort(key=lambda r: (r.report_type.value, r.version), reverse=True)

        return reports

    async def count_reports(
        self,
        case_id: str,
        report_type: Optional["ReportType"] = None,
    ) -> int:
        """Count persisted reports for a case (all versions)."""
        reports = [r for r in self._reports.values() if r.case_id == case_id]
        if report_type:
            reports = [r for r in reports if r.report_type == report_type]
        return len(reports)

    async def update_report(self, report: "CaseReport") -> "CaseReport":
        """Update report in memory."""
        from datetime import timezone

        from faultmaven.utils.serialization import to_json_compatible

        if report.report_id not in self._reports:
            raise RepositoryException(f"Report {report.report_id} not found")

        # If this is marked as current, unmark other reports of the same type for this case
        if report.is_current:
            for existing_report in self._reports.values():
                if (
                    existing_report.case_id == report.case_id
                    and existing_report.report_type == report.report_type
                    and existing_report.report_id != report.report_id
                    and existing_report.is_current
                ):
                    existing_report.is_current = False

        # Always update updated_at timestamp to reflect the modification
        report.updated_at = to_json_compatible(datetime.now(timezone.utc))

        self._reports[report.report_id] = report

        return report

    async def delete_report(self, report_id: str) -> bool:
        """Delete report from memory."""
        if report_id in self._reports:
            del self._reports[report_id]
            return True
        return False

    # ============================================================
    def clear(self):
        """Clear all cases and reports (testing utility)."""
        self._cases.clear()
        self._reports.clear()


# NOTE: Legacy PostgreSQLCaseRepository was removed (2026-03-18).
# It used a single-table JSONB schema incompatible with the current normalized schema.
# Active implementations: SQLiteCaseRepository, PostgreSQLHybridCaseRepository


# ============================================================
# Repository Exception
# ============================================================


class RepositoryException(Exception):
    """Base exception for repository errors."""

    pass
