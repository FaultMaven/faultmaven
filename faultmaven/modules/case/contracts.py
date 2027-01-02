"""Case Module Contracts

This module defines the public interfaces (contracts) for the Case vertical module.
Other modules should import from here, not from infrastructure or domain directly.

Following the design in module-organization-design.md:
- Vertical modules expose contracts through contracts.py
- Domain services use these contracts for cross-module communication
- Case module owns evidence and reports (via FK relationships)

Per module-organization-design.md (lines 592-605, 757-770):
- Domain Services (Evidence, Agent, Report) should import from Case contracts
- Case contracts export models for Case-owned tables (evidence, reports)
"""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Dict,
    List,
    Optional,
    Protocol,
    Sequence,
    Set,
    Tuple,
)
from uuid import UUID

# ============================================================
# TYPE_CHECKING imports - for type hints only
# ============================================================

if TYPE_CHECKING:
    pass  # All types now imported directly below


# ============================================================
# Import and Re-export Case-owned models
# ============================================================

# Case-owned Evidence DTOs (Case module owns evidence table per module-organization-design.md)
from faultmaven.modules.case.domain.owned_models.evidence import (
    EvidenceArtifactType,
    EvidenceLinkRequest,
    EvidenceListFilter,
    EvidenceUploadRequest,
    StorageBackend,
)

# case_messages rows: markers, flags, predicates, and the ONE constructor. They
# are the shape of a row in a table this module owns; their readers and writers
# are in other modules, which import them from here. ``append_message_row`` is
# the only way a row reaches ``Case.messages`` (#1452).
from faultmaven.modules.case.domain.owned_models.message_row import (
    EMPTY_AGENT_RESPONSE_TEXT,
    EMPTY_TURN_TEXT,
    MESSAGE_METADATA_AGENT_SYNTHESIZED,
    MESSAGE_METADATA_KB_SOURCES,
    MESSAGE_METADATA_SERVER_NOTE,
    MESSAGE_METADATA_USER_EMPTY,
    MessageRowKind,
    append_message_row,
    is_server_written_assistant_row,
    is_server_written_user_row,
    server_note_of,
)

# Case-owned Report models (Case module owns reports table per module-organization-design.md)
from faultmaven.modules.case.domain.owned_models.report import (
    PERSISTED_REPORT_TYPES,
    CaseClosureRequest,
    CaseClosureResponse,
    CaseReport,
    ReportGenerationRequest,
    ReportGenerationResponse,
    ReportRecommendation,
    ReportStatus,
    ReportType,
    RunbookMetadata,
    RunbookRecommendation,
    RunbookRef,
    RunbookSource,
)

# The turn receipt (#1888): the row a keyed turn commits with itself, so a
# retry under the same Idempotency-Key is answered with the committed turn.
from faultmaven.modules.case.domain.owned_models.turn_receipt import (
    TurnReceipt,
    TurnReceiptExistsError,
    TurnReceiptKey,
)

# ============================================================
# Repository Contract
# ============================================================


class ICaseRepository(Protocol):
    """
    Repository interface for Case persistence operations.

    This is a Protocol (structural typing) that allows any implementation
    that matches this interface to be used. Concrete implementations are:
    - CaseRepository (abstract base class in infrastructure/case_repository.py)
    - InMemoryCaseRepository
    - PostgreSQLHybridCaseRepository
    """

    async def save(
        self,
        case: "Case",
        *,
        reports: Sequence[CaseReport] = (),
        receipt: Optional[TurnReceipt] = None,
    ) -> "Case":
        """Save case to persistence layer.

        ``reports`` and ``receipt`` are written in the SAME transaction as the
        case, after it and before the commit: all of them commit, or none does
        (#1882, #1888). A ``StaleCaseException`` writes nothing. Under
        PostgreSQL RLS the rows are written under the tenant the transaction's
        BEGIN bound, the case's own, and carry the case's enterprise. Every row
        must name ``case`` (``ValueError`` otherwise). A receipt whose key the
        case already holds is refused by the table's unique key, and the whole
        save with it: ``TurnReceiptExistsError``, raised unwrapped, as
        ``StaleCaseException`` is.

        MUTATES ``case.messages``: a row missing ``message_id`` or
        ``created_at`` is completed in place, so the in-memory list carries
        what the stored rows carry (#1418). Both fields are read back — the id
        is the upsert's conflict target and the timestamp is what every read
        orders by — so a row left incomplete in memory would be re-minted and
        re-inserted, or re-stamped and reordered, on the next save. Every
        implementation does this, including the in-memory one, so a caller may
        read either field back after ``save`` on any backend.
        """
        ...

    async def get(self, case_id: str) -> Optional["Case"]:
        """Retrieve case by ID."""
        ...

    async def get_turn_receipt(
        self,
        *,
        enterprise_id: str,
        case_id: str,
        author_id: str,
        idempotency_key: str,
    ) -> Optional[TurnReceipt]:
        """The receipt a committed keyed turn left, or ``None`` (#1888).

        Keyed exactly as the table's unique key, enterprise first: that is the
        index this reads, and under RLS the enterprise the session is bound to.
        ``author_id`` is the CALLER, so a principal can only ever read back its
        own receipts.
        """
        ...

    async def list_all_case_ids(self) -> List[str]:
        """Every case row's id, regardless of state or owner.

        The reference set for the orphaned-collection sweep (case_cleanup):
        a collection is orphaned only when no case row exists at all. Under
        the multi-tenant provider a complete set requires the maintenance DB
        role (the jobs runner enforces this for cross_tenant jobs).
        """
        ...

    async def list_all_storage_refs(self) -> Set[str]:
        """Every non-null ``uploaded_files.storage_ref``, any case, any owner.

        The authority the orphan-file sweep (storage_cleanup) consults before
        deleting a stored object. Under the multi-tenant provider a complete
        set requires the maintenance DB role (the jobs runner enforces this
        for cross_tenant jobs); an RLS-scoped partial view would report live
        files as unreferenced.
        """
        ...

    async def list(
        self,
        user_id: Optional[str] = None,
        enterprise_id: Optional[str] = None,
        state: Optional["CaseState"] = None,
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
    ) -> tuple[List["Case"], int]:
        """List cases with optional filters.

        ``source`` narrows to the surface a case originated on (``copilot`` /
        ``slack`` / ``api``). It is applied in the same WHERE clause as the
        count, like every other predicate here. **A FALSY value means "no
        filter"** — implementations test ``if source:``, not
        ``if source is not None:``, so ``None`` and ``""`` both answer
        unfiltered. That is a contract, not an accident of spelling: the
        alternative makes ``""`` mean "match cases whose source is the empty
        string", which matches nothing on a column whose domain is those three
        values, and an implementation that chose differently would answer the
        same call differently from its siblings (faultmaven#1424, where
        ``InMemoryCaseRepository`` accepted ``source`` and applied nothing at
        all). Pinned by
        ``tests/unit/modules/case/test_list_applies_declared_source_1424.py``.

        ``include_empty`` gates empty cases (``current_turn == 0``): when
        ``False`` the ``current_turn > 0`` predicate is applied in SQL so it
        constrains BOTH the returned page and the total count (keeping the
        page/total pagination contract sound).

        ``shared_case_ids`` widens the owner-only scope to
        ``owned ∪ shared-to-my-teams`` (ADR-013 §D4): case ids the requester can
        read via a team share, resolved from ``resource_shares`` by the caller.
        Empty/omitted leaves the pre-existing owner-only filter.

        ``restrict_case_ids`` is the filter-by-team facet: an explicit case-id
        allowlist ANDed onto the visibility scope to narrow results to one team's
        shares (the caller resolves and authorizes the team). ``None`` = no facet;
        a non-``None`` empty list matches nothing.

        ``created_after``/``created_before`` bound ``created_at`` as a HALF-OPEN
        window, ``[created_after, created_before)`` — inclusive lower, exclusive
        upper. Implementations normalize both to UTC first; see
        ``infrastructure/created_bounds.py`` for why each of those is load-
        bearing rather than a matter of taste.

        Like ``include_empty`` they belong in the query, not in a Python
        post-filter: a bound applied after pagination would drop rows from an
        already-sliced page and disagree with the total.

        ``driven_only`` (``access=write``, ADR-020 D8) narrows the scope to the
        cases whose EFFECTIVE driver is ``user_id``
        (``COALESCE(driver_id, user_id)``), ANDed with the read scope, in the
        same WHERE clause as the count.

        An archived case is left out, of the count too, unless
        ``include_archived``: the operator's list passes it, and no public
        parameter sets it. ``search`` always leaves one out.
        """
        ...

    async def list_marked_case_ids(self, enterprise_id: str) -> Set[str]:
        """The enterprise's cases marked as being deleted (``deleting_since``)."""
        ...

    async def mark_deleting(self, case_id: str) -> None:
        """Set ``deleting_since`` where it is null and commit, in a transaction
        of its own. A row already marked, or gone, is not an error.

        Raises ``CommitOutcomeUnknown`` itself when the COMMIT was not answered:
        the mark may have landed. After any other error nothing was written."""
        ...

    async def delete(
        self,
        case_id: str,
        *,
        deletion: "CaseDeletion",
        before_commit: Optional["BeforeCommit"] = None,
    ) -> bool:
        """Delete the case row (#1016), in ONE transaction with its
        ``resource_shares`` rows and its ``case_deleted`` audit row, built from
        ``deletion``. Commits only when the row was there; otherwise rolls back
        and returns ``False``, so a second, concurrent delete audits nothing.

        ``before_commit`` is awaited with the transaction's session once the row
        is deleted, and never when there was none. If it raises, nothing is
        deleted. The caller bounds it: the transaction is open meanwhile.

        The row goes last: ``CaseService`` clears every other store first and
        calls this only when all of them were cleared.
        """
        ...

    async def search(
        self,
        query: str,
        user_id: Optional[str] = None,
        enterprise_id: Optional[str] = None,
        state: Optional["CaseState"] = None,
        limit: int = 20,
        shared_case_ids: Optional[List[str]] = None,
        restrict_case_ids: Optional[List[str]] = None,
        driven_only: bool = False,
    ) -> tuple[List["Case"], int]:
        """Search cases by text query.

        ``state`` narrows the result to one lifecycle state, as ``list`` does,
        and belongs in the same WHERE clause as the text predicate for the same
        reason ``list``'s filters do: search applies its ``limit`` in SQL, so a
        state applied in Python afterwards would thin an already-limited page —
        and would answer "no matching cases" whenever the limit happened to be
        filled by rows in other states.

        ``shared_case_ids`` widens the owner-only scope to
        ``owned ∪ shared-to-my-teams`` (ADR-013 §D4); ``restrict_case_ids`` is the
        filter-by-team facet that narrows to one team's shares;
        ``driven_only`` narrows to the cases the caller drives. See ``list``.

        Returns ``(page, total_count)``, where the total is the count of ALL
        matches — computed from the same WHERE clause, before the ``limit``,
        exactly as ``list`` computes it. Three implementations used to return
        ``len(page)`` here, which is the page length wearing the name of a
        total; nothing reads the value today (``search_cases`` discards it and
        the route is ``response_model=List[CaseSummary]``), which is why it
        stayed wrong. Same safe-direction divergence ``list`` documents: a raw
        COUNT over-reports if a row fails to hydrate, and never hides one.
        """
        ...

    async def add_message(self, case_id: str, message_dict: dict) -> bool:
        """Add a message to a case."""
        ...

    async def get_messages(
        self, case_id: str, limit: int = 50, offset: int = 0
    ) -> List[dict]:
        """Get messages for a case with pagination."""
        ...

    async def update_activity_timestamp(self, case_id: str) -> bool:
        """Update case last_activity_at timestamp."""
        ...

    async def save_progress(self, case: "Case") -> "Case":
        """Write ``case.progress`` alone, compare-and-swap on ``version``
        (#2636): the version is bumped, so a turn holding an older copy fails
        with a version conflict rather than writing it back, and
        ``updated_at`` is kept, so no case list re-sorts. Nothing else on the
        case is written, and no save-time derivation runs. Raises
        ``StaleCaseException`` when the stored version moved; on success
        ``case.version`` is the new one and the case is returned."""
        ...

    async def update_metadata_fields(
        self,
        case_id: str,
        *,
        title: Optional[str] = None,
        description: Optional[str] = None,
        outcome: Optional["CaseOutcome"] = None,
        expected_version: Optional[int] = None,
    ) -> bool:
        """Scoped update of cosmetic metadata fields (title, description).

        Does NOT bump ``cases.version``. These fields are not part of
        the investigation state machine — they're labels shown to the
        user. Concurrent writes to title/description must not invalidate
        an in-flight turn's save (which can take tens of seconds during
        an LLM tool loop).

        Status/closure_reason still go through the versioned ``save``
        path because they are investigation state.

        ``outcome``: the case outcome record folded over the new description
        (#2811), written in the same UPDATE as ``progress.outcome`` alone,
        and only while the stored version is ``expected_version``, which it
        does not bump either. False when no row was updated: the case is
        gone, or (with ``outcome``) its version moved.
        """
        ...

    async def update_evidence_vectorized(
        self, case_id: str, evidence_id: str, vectorized: bool
    ) -> bool:
        """Update the `vectorized` flag on a single evidence row.

        Scoped single-field update — does not rewrite the case aggregate.
        Safe to call from background tasks holding a stale Case snapshot,
        since it touches only the one column on the one row.
        """
        ...

    async def delete_evidence(self, case_id: str, evidence_id: str) -> bool:
        """Delete a single evidence row.

        The aggregate save(case) does NOT delete these rows (its upserts are
        purely additive), so targeted removal has to be explicit. (Deleting
        the whole case still removes them — the FK is ON DELETE CASCADE.)
        Returns True if a row was removed, False if no such evidence existed.
        """
        ...

    async def delete_uploaded_file(self, case_id: str, file_id: str) -> bool:
        """Delete a single uploaded_file row.

        The aggregate save(case) does NOT delete these rows (its upserts are
        purely additive), so targeted removal has to be explicit. (Deleting
        the whole case still removes them — the FK is ON DELETE CASCADE.)
        Returns True if a row was removed, False if no such file existed.
        """
        ...

    async def get_analytics(self, case_id: str) -> Dict[str, Any]:
        """Compute analytics for a case."""
        ...

    async def add_report(self, report: CaseReport) -> CaseReport:
        """Save report to persistence layer."""
        ...

    async def get_report(self, report_id: str) -> Optional[CaseReport]:
        """Retrieve a report by ID."""
        ...

    async def get_reports(
        self,
        case_id: str,
        report_type: Optional[ReportType] = None,
        include_history: bool = False,
        only_current: bool = False,
    ) -> List[CaseReport]:
        """Get reports for a case with optional filtering."""
        ...

    async def count_reports(
        self,
        case_id: str,
        report_type: Optional[ReportType] = None,
    ) -> int:
        """Count persisted reports for a case, optionally filtered by type.

        Counts ALL rows (every regeneration adds a new row), not just the
        current one — this is the metric the regeneration cap enforces.
        Used by ReportGenerationService to gate further regenerations and
        by the milestone engine to compute the "N regenerations remaining"
        label on the regen affordance.
        """
        ...

    async def update_report(self, report: CaseReport) -> CaseReport:
        """Update an existing report."""
        ...

    async def delete_report(self, report_id: str) -> bool:
        """Delete a report by ID."""
        ...

    async def reassign_driver(
        self,
        case_id: str,
        *,
        driver_id: Optional[str],
        expected_version: int,
        change: "CaseDriverChange",
    ) -> Optional[int]:
        """Set the stored driver (ADR-020 D4), versioned: one compare-and-swap
        on ``cases.version`` that bumps it, and the ``case_driver_changed``
        audit row, in ONE transaction.

        ``driver_id`` is the STORED value — ``None`` when the creator is to
        drive. Returns the new version, or ``None`` when the row's version is
        no longer ``expected_version`` (nothing written); the caller reloads
        and re-decides. The bump is what makes an in-flight turn's save fail
        with a version conflict.
        """
        ...

    async def update_runbook_use(
        self,
        case_id: str,
        *,
        driver_id: str,
        use_runbooks: bool,
        use_builtin_runbooks: bool,
    ) -> bool:
        """Write the two runbook switches (``Case.runbook_use``) iff
        ``driver_id`` is the effective driver and the case is open: not
        finished, being deleted or archived. The one writer of them after
        creation: ``save`` leaves them as stored. Bumps no version, so a turn
        in flight ends under what it loaded. Returns whether it wrote.
        """
        ...

    async def release_driver(
        self, case_id: str, *, driver_id: str, change: "CaseDriverChange"
    ) -> bool:
        """Hand a case back to its creator (ADR-020 D3), iff ``driver_id`` still
        drives it by assignment: ``driver_id`` set to NULL, ``version`` bumped,
        and the audit row, in ONE transaction. Conditional on the stored driver
        rather than on a version, so a concurrent turn's save cannot make a
        release miss. Returns whether the row changed.
        """
        ...

    async def list_cases_driven_by(self, user_id: str) -> List["DrivenCase"]:
        """Every case ``user_id`` drives BY ASSIGNMENT (``driver_id = user_id``),
        as the light rows a release decides on. A case its creator drives with
        the column NULL is not one: there is nothing to release.
        """
        ...

    async def count_cases_created_by(self, user_id: str) -> int:
        """How many cases ``user_id`` CREATED (``cases.user_id = user_id``),
        in any state. An account that created any cannot be deleted (#1923).
        """
        ...

    # Standalone evidence operations (create/get/list/delete/link/update,
    # set/get primary) were removed in storage redesign 2026-04 phase 2.
    # Standalone evidence path is deleted; evidence is case-tied only and
    # accessed via `case.evidence` loaded by the case repository.


# ============================================================
# DTOs (Data Transfer Objects) for Cross-Module Use
# ============================================================


class CaseStateDTO(str, Enum):
    """Public case state enum for cross-module use.

    MUST mirror ``domain.models.lifecycle.CaseState``, which is the single authority on
    the lifecycle; the persistence enum mirrors it too. Adding a state means
    changing all three plus a migration. Parity is enforced by
    ``tests/unit/modules/case/test_case_state_dto_parity.py``.
    """

    INQUIRY = "inquiry"
    INVESTIGATING = "investigating"
    RESOLVED = "resolved"
    CLOSED = "closed"


@dataclass
class CaseDTO:
    """Public case representation for cross-module use.

    This DTO exposes only the fields needed by other modules,
    hiding internal case implementation details.
    """

    case_id: str
    title: str
    state: CaseStateDTO
    user_id: str
    enterprise_id: Optional[str] = None
    organization_id: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


# Re-export domain models so other modules can import them from
# ``case.contracts`` instead of reaching into ``case.domain.models``
# directly (per the layer-boundary import-linter contract).
from faultmaven.modules.case.domain.models.archiving import (
    CLEARED_FOR,
    TRIM_AFTER,
    ArchivingEnd,
    ArchivingStopped,
    MarkedCase,
)
from faultmaven.modules.case.domain.models.case import Case
from faultmaven.modules.case.domain.models.causal import (
    CausalEdge,
    CausalNode,
    InterventionQuadrant,
    NodeEvidenceLink,
    NodeState,
    NodeType,
    ValidationMethod,
)
from faultmaven.modules.case.domain.models.chat_data import (
    MAX_CHAT_DATA_ANCHORS,
    MAX_CHAT_DATA_BLOCK_CHARS,
    MAX_CHAT_DATA_BLOCKS,
    ChatDataOffer,
    ChatDataOfferState,
    block_key,
)
from faultmaven.modules.case.domain.models.conclusion import (
    CONFIRMED_ESTABLISHED_BY,
    ConfidenceLevel,
    RootCauseConclusion,
    WorkingConclusion,
    established_by_for_display,
    mechanism_for_display,
    normalize_stored_report_content,
)
from faultmaven.modules.case.domain.models.deletion import (
    BeforeCommit,
    CaseDeleteOutcome,
    CaseDeletion,
    CaseRecordIds,
)
from faultmaven.modules.case.domain.models.documentation import (
    STANDING_JOURNAL_TYPES,
    DocumentationData,
    DocumentType,
    EscalationState,
    EscalationType,
    GeneratedDocument,
    JournalEntry,
)
from faultmaven.modules.case.domain.models.driver import (
    CaseDriverChange,
    CaseDriverChangeReason,
    DrivenCase,
)
from faultmaven.modules.case.domain.models.evidence import (
    CaseEntity,
    EntityType,
    Evidence,
    EvidenceCategory,
    EvidenceSourceType,
    EvidenceStance,
    UploadedFile,
    is_default_case_title,
    is_minted_filename,
    minted_filename_phrase,
)
from faultmaven.modules.case.domain.models.evidence_needs import (
    EvidenceNeed,
    NeedObtainability,
    NeedPriority,
    NeedPurpose,
    NeedState,
)
from faultmaven.modules.case.domain.models.hypothesis import (
    TERMINAL_HYPOTHESIS_STATES,
    Hypothesis,
    HypothesisCategory,
    HypothesisEvidenceLink,
    HypothesisGenerationMode,
    HypothesisState,
)
from faultmaven.modules.case.domain.models.lifecycle import (
    CLOSURE_REASON_LABELS,
    CLOSURE_REASON_SHORT_LABELS,
    CLOSURE_REASON_TITLES,
    SOLUTION_LABELS,
    CaseAction,
    CaseSeverity,
    CaseState,
    CloseEligibility,
    ClosureReason,
    DispositionEligibility,
    InvestigationStrategy,
    ResolveEligibility,
    SolutionRow,
    closure_reason_table,
)
from faultmaven.modules.case.domain.models.metadata import (
    CaseMetadata,
    CaseMetadataNotGrantedError,
    CaseMetadataRefusedError,
    CaseMetadataUnavailableError,
)
from faultmaven.modules.case.domain.models.offer import (
    AnswerKind,
    AnswerVia,
    Offer,
    OfferAnswer,
    OfferBasis,
    OfferKind,
    OfferOrigin,
    OfferPremise,
    OfferRecord,
    ResolveRequest,
)
from faultmaven.modules.case.domain.models.outcome import (
    CURRENT_OUTCOME_SHAPE,
    AttemptOutcome,
    BindableRows,
    CaseOutcome,
    CauseAssuranceGrade,
    CauseOutcome,
    ClosureEligibility,
    ClosureOutcome,
    ConfirmationGap,
    Demotion,
    DisconfirmationPair,
    FinalAt,
    FixWindowRecord,
    FixWindowState,
    MitigationOutcome,
    MitigationRefusalReason,
    NoConfirmingWindow,
    NoWindowKind,
    PendingCheckReason,
    PoolEmptyReason,
    ProblemOutcome,
    RecheckReason,
    RecheckWhy,
    ResolutionOutcome,
    ResolutionReason,
    ResolutionVerdict,
    UnboundRecheck,
    UncitedKind,
    UncitedRecheck,
    WritePoint,
    cause_row_shortlist,
)
from faultmaven.modules.case.domain.models.problem import (
    PROBLEM_ON_HOLD,
    InquiryData,
    InvestigationStage,
    PendingRevision,
    PreliminaryUrgency,
    ProblemInvalidation,
    ProblemStatementRecord,
    ProblemStatus,
    ProblemVerification,
    StagedCauseWork,
    StatementRecordKind,
    TemporalState,
    UrgencyLevel,
)
from faultmaven.modules.case.domain.models.progress import (
    DECLARED_STABLE,
    PROCEED_UNMITIGATED,
    CauseState,
    InvestigationProgress,
    MitigationDisposition,
    MitigationRecord,
    SolutionFeasible,
    SolutionState,
    VerificationStatus,
)
from faultmaven.modules.case.domain.models.solution import (
    NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON,
    ActionAttempt,
    InvestigationActionType,
    ProposedAction,
    Solution,
    SolutionOutcome,
    SolutionType,
    action_content_key,
    executed_actions,
    fix_identity,
    in_acceptance_order,
    is_workaround_downgrade,
    reported_change_turns,
    solution_content_key,
    solution_display_title,
    solution_display_titles,
    solution_outcome,
    solution_title,
    solution_type_label,
    titled_by_type,
    unregistered_reported_changes,
)
from faultmaven.modules.case.domain.models.turn import (
    MAX_SYSTEM_NOTICE_CHARS,
    MAX_SYSTEM_NOTICES,
    NON_INVESTIGATIVE_OUTCOMES,
    NOTICE_CUT_MARKER,
    FixCause,
    InvestigationMomentum,
    PromptAllocation,
    PromptSectionCut,
    TerminalConfirmedVia,
    TurnOutcome,
    TurnProgress,
    TurnRunbooks,
)

# ============================================================
# Cross-enterprise metadata read (ADR-012 D9)
# ============================================================


class ICaseMetadataReader(Protocol):
    """Every enterprise's cases as :class:`CaseMetadata` — never their content.

    PostgreSQL only, and needed only under ``TENANT_PROVIDER=multi``: there the
    web process's database role is scoped by row-level security to one
    enterprise, so an ordinary case query cannot answer "all tenants". The
    implementation reads through ``SECURITY DEFINER`` functions bounded twice:
    by a result type with no column sourced from a title, a description or
    other user text, and by ``EXECUTE`` granted to the runtime role only.
    """

    async def list_case_metadata(
        self,
        *,
        state: Optional[CaseState],
        source: Optional[str],
        limit: int,
        offset: int,
    ) -> Tuple[List[CaseMetadata], int]:
        """One page of cases across every enterprise, newest update first,
        and the number of matches in all enterprises (not the page length).

        Raises:
            CaseMetadataNotGrantedError: the connected role lacks EXECUTE.
            CaseMetadataRefusedError: the database refused the read for another
                reason (row-level security would have filtered it, a schema
                privilege is missing).
            CaseMetadataUnavailableError: the database function is missing
                (and the base class of the above).
        """
        ...


# ============================================================
# The case driver's ports (ADR-020)
# ============================================================


class ICaseDriverRelease(Protocol):
    """Hand cases back to their creators around an operation outside the
    case module that takes a driver's read access away (ADR-020 D3).

    Implemented by the case service, called by the auth module's team and
    account services. Each method decides which of the account's driven cases
    would lose (or have lost) their driver's read access once the caller's own
    write lands, and releases exactly those. It is called TWICE, because the
    caller's write commits in a store this module cannot share a transaction
    with:

    - FIRST, before the write, so the driver is never left pinned to a case
      they can no longer read. Release-first fails safe: if the write then
      fails or is refused, the case has handed back to its creator needlessly,
      with an audited reason, and the creator can reassign it again.
    - AGAIN, after the write, because a reassignment can land between the
      first pass and the write and make a new driver depend on the read path
      the write removes. Each release is conditional on the stored driver and
      audited, so the second pass is idempotent.

    Returns how many cases were released.
    """

    async def release_drivers_for_team_leave(
        self, *, enterprise_id: str, team_id: str, user_id: str
    ) -> int:
        """``user_id`` leaves ``team_id``: release every case they drive that is
        shared with ``team_id`` and with no other team of theirs."""
        ...

    async def release_drivers_for_deactivation(
        self, *, user_id: str, actor_user_id: Optional[str]
    ) -> int:
        """``user_id`` is deactivated: release every case they drive."""
        ...


class ICaseCreatorCount(Protocol):
    """How many cases an account created (#1923).

    Implemented by the case service, called by the auth module before it
    deletes an account. An account that created a case cannot be deleted:
    ``cases.user_id`` refuses the delete (``ON DELETE RESTRICT`` on PostgreSQL,
    a ``BEFORE DELETE`` trigger on SQLite), so the operator is told how many to
    move with ``fm-reassign-cases`` BEFORE anything is revoked. The count is
    the early, explanatory answer; the key is the guarantee.
    """

    async def count_cases_created_by(self, user_id: str) -> int:
        """How many cases ``user_id`` created, in any state."""
        ...


class ICaseStoreEraser(Protocol):
    """Clears one store of everything it holds for a case (#1016).

    ``CaseService.hard_delete_case`` runs every eraser before it marks the case as
    being deleted and again before the case row is deleted, and deletes the row
    only when all of them returned. Each lives in
    the module that owns its store and is bound by the composition root.
    """

    #: The store's name in the ``case_deleted`` audit row.
    store_name: str

    async def erase_case(self, case_id: str, enterprise_id: str) -> int:
        """Remove what the store holds for ``case_id``; return how many items
        were removed (0 when there was nothing to remove).

        Raises when the store cannot be cleared, which keeps the case row so a
        retry can finish the delete. Idempotent: a second run removes 0.
        """
        ...


class CaseAccount(Protocol):
    """The account fields the case module reads: names for the case rows
    (ADR-020 D5), the facts that make an account a driver candidate (D4), and
    what its new cases start with.
    Never an email address."""

    user_id: str
    display_name: str
    is_active: bool
    account_kind: str
    #: What this account's new cases start with; ``None``: the deployment's
    #: default.
    use_runbooks: Optional[bool]
    use_builtin_runbooks: Optional[bool]


class ICaseArchiver(Protocol):
    """Archives the finished cases of the enterprise that the caller has bound
    (#3576), for ``infrastructure/tasks/archive_cases.py``."""

    async def without_an_end(self, enterprise_id: str) -> List[str]:
        """The finished cases that have no end time, by id. None is ever due."""
        ...

    def due_cases(
        self, enterprise_id: str, *, now: datetime, start: Optional[date]
    ) -> AsyncIterator[Tuple[str, datetime]]:
        """Each case that is due at ``now``, and since when, the one that ended
        first in front. Without a ``start``, those whose 90 days have passed."""
        ...

    async def archive(
        self, case_id: str, enterprise_id: str, start: date, *, accept_missing: bool
    ) -> ArchivingEnd:
        """Archive the case if it is due. ``accept_missing``: also when uploads of
        it are not in storage. Whatever happens, the case is as it was, or it is
        archived. Refused while an upload differs from that of an archive that an
        undo kept. ``ArchivingStopped`` when a store does not answer."""
        ...

    async def marked_cases(self, enterprise_id: str) -> List[MarkedCase]: ...

    async def check(
        self,
        case_id: str,
        enterprise_id: str,
        *,
        renew: bool,
        accept_missing: bool,
        wrong: str = "",
    ) -> ArchivingEnd:
        """Look at the archive that counts of a marked case. With ``renew``, write a
        new one if it needs one: ``accept_missing`` is then as for ``archive``.
        ``wrong``: what ``trim`` found, and then it is not looked at again. Refused
        while an upload differs from the one archived."""
        ...

    async def trim(
        self, case_id: str, enterprise_id: str, *, remove: bool
    ) -> ArchivingEnd:
        """Read the archive of a marked case in full and compare it with the case.
        If nothing is missing and both are equal, and with ``remove``, remove the
        case's live data. Whatever happens, the case is whole or it is trimmed."""
        ...

    async def clear(self, case_id: str, enterprise_id: str) -> ArchivingEnd:
        """Clear the other stores of a trimmed case, except its uploads, its archive
        and the runbook drafts. One that is down is in ``down`` of the end."""
        ...

    async def undone_cases(self, enterprise_id: str, since: datetime) -> List[str]: ...

    async def clear_undone(self, case_id: str, enterprise_id: str) -> ArchivingEnd:
        """Remove the archives that an undo left of a case in storage."""
        ...


class ICaseAccountReader(Protocol):
    """The accounts among ``user_ids`` anchored to ``enterprise_id``, in one
    read; an id anchored elsewhere, or naming nobody, is absent. The user
    repository satisfies it (``get_many_in_enterprise``)."""

    async def get_many_in_enterprise(
        self, enterprise_id: str, user_ids: Sequence[str]
    ) -> List[CaseAccount]: ...


# ============================================================
# Module Exports
# ============================================================

__all__ = [
    "EMPTY_AGENT_RESPONSE_TEXT",
    "EMPTY_TURN_TEXT",
    "MESSAGE_METADATA_AGENT_SYNTHESIZED",
    "MESSAGE_METADATA_KB_SOURCES",
    "MESSAGE_METADATA_SERVER_NOTE",
    "MESSAGE_METADATA_USER_EMPTY",
    "MessageRowKind",
    "append_message_row",
    "is_server_written_assistant_row",
    "is_server_written_user_row",
    "server_note_of",
    # Repository and Service Contracts
    "ICaseRepository",
    "ICaseMetadataReader",
    "ICaseDriverRelease",
    "ICaseCreatorCount",
    "ICaseAccountReader",
    "ICaseArchiver",
    "ICaseStoreEraser",
    "CaseAccount",
    "CaseMetadataUnavailableError",
    "CaseMetadataNotGrantedError",
    "CaseMetadataRefusedError",
    # DTOs
    "CaseStateDTO",
    "CaseDTO",
    # Case-owned Evidence DTOs (per module-organization-design.md)
    "EvidenceArtifactType",
    "StorageBackend",
    "EvidenceUploadRequest",
    "EvidenceLinkRequest",
    "EvidenceListFilter",
    # Case-owned Report models (per module-organization-design.md)
    "ReportType",
    "PERSISTED_REPORT_TYPES",
    "ReportStatus",
    "RunbookSource",
    "RunbookMetadata",
    "CaseReport",
    "RunbookRef",
    "RunbookRecommendation",
    "ReportRecommendation",
    "ReportGenerationRequest",
    "ReportGenerationResponse",
    "CaseClosureRequest",
    "CaseClosureResponse",
    # Case-owned turn receipts (#1888)
    "TurnReceipt",
    "TurnReceiptExistsError",
    "TurnReceiptKey",
    # Case domain models
    "CLEARED_FOR",
    "TRIM_AFTER",
    "ArchivingEnd",
    "ArchivingStopped",
    "MarkedCase",
    "BeforeCommit",
    "Case",
    "CaseAction",
    "CaseDeleteOutcome",
    "CaseDeletion",
    "CaseRecordIds",
    "CaseDriverChange",
    "CaseDriverChangeReason",
    "CaseMetadata",
    "CaseSeverity",
    "CaseState",
    "ClosureReason",
    "CLOSURE_REASON_LABELS",
    "CLOSURE_REASON_SHORT_LABELS",
    "CLOSURE_REASON_TITLES",
    "SOLUTION_LABELS",
    "SolutionRow",
    "closure_reason_table",
    "CloseEligibility",
    "DispositionEligibility",
    "ResolveEligibility",
    "AnswerKind",
    "AnswerVia",
    "Offer",
    "OfferAnswer",
    "OfferBasis",
    "OfferKind",
    "OfferOrigin",
    "OfferPremise",
    "OfferRecord",
    "ResolveRequest",
    "CausalEdge",
    "CausalNode",
    "CauseAssuranceGrade",
    "CauseState",
    # The case outcome record (#2615 stage S1)
    "CURRENT_OUTCOME_SHAPE",
    "AttemptOutcome",
    "BindableRows",
    "cause_row_shortlist",
    "CaseOutcome",
    "CauseOutcome",
    "ClosureEligibility",
    "ClosureOutcome",
    "ConfirmationGap",
    "Demotion",
    "DisconfirmationPair",
    "FinalAt",
    "FixWindowRecord",
    "FixWindowState",
    "MitigationOutcome",
    "MitigationRefusalReason",
    "NoConfirmingWindow",
    "NoWindowKind",
    "PendingCheckReason",
    "PoolEmptyReason",
    "ProblemOutcome",
    "ResolutionOutcome",
    "ResolutionReason",
    "RecheckReason",
    "RecheckWhy",
    "ResolutionVerdict",
    "UncitedKind",
    "UncitedRecheck",
    "UnboundRecheck",
    "WritePoint",
    "ConfidenceLevel",
    "InquiryData",
    "DocumentationData",
    "DocumentType",
    "DrivenCase",
    "EscalationState",
    "EscalationType",
    "Evidence",
    "EvidenceCategory",
    "EvidenceNeed",
    "EvidenceSourceType",
    "EvidenceStance",
    "GeneratedDocument",
    "Hypothesis",
    "HypothesisCategory",
    "HypothesisEvidenceLink",
    "HypothesisGenerationMode",
    "HypothesisState",
    "InvestigationMomentum",
    "InvestigationProgress",
    "InvestigationStage",
    "InvestigationStrategy",
    "JournalEntry",
    "STANDING_JOURNAL_TYPES",
    "NeedObtainability",
    "NeedPriority",
    "NeedPurpose",
    "NeedState",
    "NodeEvidenceLink",
    "NodeState",
    "NodeType",
    "InterventionQuadrant",
    "ValidationMethod",
    "PreliminaryUrgency",
    "PendingRevision",
    "ChatDataOffer",
    "block_key",
    "ChatDataOfferState",
    "MAX_CHAT_DATA_ANCHORS",
    "MAX_CHAT_DATA_BLOCKS",
    "MAX_CHAT_DATA_BLOCK_CHARS",
    "ProblemInvalidation",
    "ProblemStatementRecord",
    "ProblemStatus",
    "PROBLEM_ON_HOLD",
    "ProblemVerification",
    "StagedCauseWork",
    "StatementRecordKind",
    "RootCauseConclusion",
    "Solution",
    "SolutionFeasible",
    "SolutionOutcome",
    "SolutionState",
    "SolutionType",
    "CONFIRMED_ESTABLISHED_BY",
    "action_content_key",
    "executed_actions",
    "fix_identity",
    "NO_SYMPTOM_EVIDENCE_DOWNGRADE_REASON",
    "is_workaround_downgrade",
    "in_acceptance_order",
    "reported_change_turns",
    "solution_content_key",
    "solution_display_title",
    "solution_display_titles",
    "solution_outcome",
    "solution_title",
    "solution_type_label",
    "titled_by_type",
    "unregistered_reported_changes",
    "established_by_for_display",
    "mechanism_for_display",
    "normalize_stored_report_content",
    "MitigationRecord",
    "DECLARED_STABLE",
    "PROCEED_UNMITIGATED",
    "MitigationDisposition",
    "TemporalState",
    "TERMINAL_HYPOTHESIS_STATES",
    "NON_INVESTIGATIVE_OUTCOMES",
    "MAX_SYSTEM_NOTICES",
    "MAX_SYSTEM_NOTICE_CHARS",
    "NOTICE_CUT_MARKER",
    "is_default_case_title",
    "TerminalConfirmedVia",
    "TurnOutcome",
    "TurnProgress",
    "TurnRunbooks",
    "PromptAllocation",
    "PromptSectionCut",
    "FixCause",
    "UploadedFile",
    "UrgencyLevel",
    "VerificationStatus",
    "WorkingConclusion",
]
