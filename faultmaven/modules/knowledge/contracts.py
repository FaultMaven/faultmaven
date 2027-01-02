"""Knowledge Module Contracts

This module defines the public interfaces (contracts) for the Knowledge vertical module.
Other modules should import from here, not from infrastructure or domain directly.

Following the design in module-organization-design.md:
- Vertical modules expose contracts through contracts.py
- Domain services use these contracts for cross-module communication
"""

from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    List,
    Optional,
    Protocol,
    Sequence,
    Set,
)

if TYPE_CHECKING:
    from faultmaven.models.api import Source
    from faultmaven.models.interfaces import AdmittedRow
    from faultmaven.modules.knowledge.domain.models.knowledge_item import KnowledgeItem


# ============================================================
# Service Contracts
# ============================================================


class IKnowledgeService(Protocol):
    """Service interface for Knowledge business logic.

    Every KB read door — the knowledge-base question lookup, the
    ``kb_qa`` tool, ``POST /knowledge/search`` and runbook dedup — admits a
    chunk only through :meth:`admitted_generations` (#2397, #2388): the stores
    apply it as their ``admit`` callback and never read ``knowledge_items``
    themselves. Which rows a caller may read stays the vector filter's
    decision (``build_kb_scope_filter``, carried to the tool on
    ``ToolContext``).
    """

    async def builtin_document_ids(self) -> List[str]:
        """The id of every built-in runbook with a row, published or not.
        Raises when the read fails, never an empty answer for a failure."""
        ...

    async def holds_any(self, where: "Dict[str, Any]") -> bool:
        """Whether the knowledge base has anything a search under ``where``
        could return. Raises when the read fails."""
        ...

    async def admitted_generations(
        self, document_ids: Sequence[str]
    ) -> "Dict[str, AdmittedRow]":
        """Of ``document_ids``, each whose row is complete, published and not
        marked as being deleted, mapped to the ``vector_generation``, title and tags
        that row carries.

        The one KB retrieval admission check (#2397), in ONE query: a chunk is
        served only when its parent is in the answer and the chunk carries its
        parent's generation (#2388), so an incomplete ingest's row, an
        unpublished built-in, vectors with no row at all and another lifetime's
        chunks under a live id are never served. No caller identity —
        visibility is the vector filter's. Raises ``KnowledgeBaseError``
        (``KNOWLEDGE_ADMISSION_UNAVAILABLE``) when the check cannot run, and
        never answers the empty set for a failure: each door then fails as it
        does on a store error (#943, #944).
        """
        ...

    async def delete_document(
        self, document_id: str, requested_by: Optional[str] = None
    ) -> Dict[str, Any]:
        """Remove a document: hard-delete an authored one, unpublish a built-in.

        Returns ``{"success": True, "document_id", "action"}`` once the row change
        has committed: from then on no chunk of the document is retrievable
        through a KB door, because no door admits a chunk whose row is gone,
        unpublished or marked as being deleted. The action is ``"deleted"``,
        ``"unpublished"``, or ``"will_finish"``: the document is marked, and this
        call could not confirm that the delete ended (#3566). Returns
        ``{"success": False, "error"}`` when the document is absent or no row
        could be changed. ``requested_by`` is the account that asked, for the
        deletion records.
        """
        ...

    async def get_document(self, document_id: str) -> Optional[Dict[str, Any]]:
        """Get a specific document by ID — the TRUSTED, unscoped load.

        Has no actor and applies no visibility rule. It backs the write-policy
        check and internal ingestion, so it must keep reaching rows the caller
        could not list. Never answer an actor-facing read from it. ``None``
        means there is no such document; a failed read raises.
        """
        ...

    async def get_document_visible(
        self,
        document_id: str,
        user: Optional[Any] = None,
        team_ids: Optional[list] = None,
    ) -> Optional[Dict[str, Any]]:
        """Get a document by ID scoped to what the requester may see (#867).

        The ACTOR-FACING counterpart of :meth:`get_document`: global ∪ own ∪
        shared-to-my-teams, published-or-mine. Returns None both for an absent
        id and for one the requester cannot see, so the two are
        indistinguishable. Implementations that cannot evaluate the rule must
        raise, never return None nor fall back to the unscoped load.
        """
        ...

    async def visible_document_ids(
        self,
        document_ids: List[str],
        user: Optional[Any] = None,
        team_ids: Optional[List[str]] = None,
    ) -> "Set[str]":
        """The subset of ``document_ids`` the requester may read, in ONE query.

        Batched :meth:`get_document_visible`, same rule. Must fail closed: an
        implementation that cannot evaluate the rule answers the empty set.
        """
        ...

    async def get_relevant_snippet(
        self, document_id: str, query: str, max_lines: int = 5
    ) -> Optional[Dict[str, Any]]:
        """Pick the document window that best matches a query, lexically.

        Named for what it does. It was ``get_semantic_snippet``, which no
        implementation ever was: the ranking is word overlap over the live
        document text, with no embedding and no vector search (#1288). The old
        name is what a reader — and the rate limiter's cost classification —
        took as evidence that this endpoint embeds.
        """
        ...


class IConversionService(Protocol):
    """Service interface for document-to-runbook conversion."""

    async def convert_document(
        self,
        file_path: Any,
        content_type: str,
        original_filename: str,
        scope: str,
        user_id: str,
        enterprise_id: Optional[str],
        team_id: Optional[str] = None,
    ) -> Any:
        """Convert a document to one or more runbook drafts.

        ``enterprise_id`` is **required and has no default**, deliberately. It
        may be ``None`` — that states "no explicit enterprise; stamp the one
        this request is bound to", which the implementation resolves through
        ``writable_enterprise_id`` — but a caller has to say so. A defaulted
        tenancy parameter is the #1143 trap: a call site that simply forgets it
        writes under whatever the ambient context happens to hold, which on
        SQLite is silent and under multi-tenant PostgreSQL is an opaque
        row-level-security refusal several frames later.
        """
        ...

    async def get_conversion(self, conversion_id: str, user_id: str) -> Optional[Any]:
        """Get conversion job details."""
        ...

    async def verify_draft(
        self, conversion_id: str, draft_id: str, user_id: str
    ) -> Optional[Any]:
        """Promote draft to verified status. The runbook's ``verified_by`` names
        the verifier by the display name on their account, never a username
        (#1924)."""
        ...


class IConversionTraceEraser(Protocol):
    """Purges the LLM traces of one document conversion (#2575): the draft and
    document deletes run it before any row changes. The composition root binds
    the eraser the case delete runs first (#2102), so all three fail closed
    alike."""

    async def erase_conversion(self, conversion_id: str, enterprise_id: str) -> int:
        """Remove the traces tagged with the conversion and its enterprise;
        return how many. Raises when they cannot be removed."""
        ...


# ============================================================
# DTOs for cross-module communication
# ============================================================


# Re-export enums for external use
from faultmaven.modules.knowledge.domain.models.knowledge_item import (
    KnowledgeItemType,
    VerificationLevel,
)
from faultmaven.modules.knowledge.taxonomy import RunbookDomain, render_vocabulary

# ============================================================
# Note: KnowledgeService reads and writes vectors through IKnowledgeVectorStore
# (faultmaven/models/interfaces.py), implemented by KnowledgeVectorStore
# (faultmaven/infrastructure/knowledge/knowledge_vector_store.py).
# ============================================================


# ============================================================
# Domain Taxonomy — FaultMaven's territory
# ============================================================

#: The engineering domains FaultMaven troubleshoots, and the single definition
#: of its territory: ``taxonomy.RunbookDomain``, the runbook ``domain``
#: vocabulary.
#:
#: That vocabulary gates KB ingestion: a runbook declaring a domain outside it
#: is rejected. The prose helpers below publish it because the *agent* side needs the same answer
#: to "what is FaultMaven for?" and was improvising its own prose versions
#: instead — "engineering work" in the out-of-band classifier, "technical
#: questions" in INQUIRY triage — while the case model carried no domain at all.
#:
#: Converted: the self-knowledge profile, both aside lanes, the every-turn
#: self-reference rule, the orientation reply, and the out-of-band router — the
#: site that decides which LANE a message enters, and therefore the one whose
#: definition of scope actually binds.
#:
#: NOT converted, on purpose: INQUIRY triage still says "use kb_qa for technical
#: questions" and leaves "technical" to the model. It names this vocabulary only
#: to say what the knowledge base HOLDS, never to decide what may be searched. A
#: draft of that change did gate the search on these seven names and was
#: reverted: it is the admission gate the paragraph above forbids, it is
#: redundant with the retrieval relevance floor, which already declines to
#: answer from off-topic chunks, and it justified itself with a claim about KB
#: contents that a prompt cannot make (#943). Do not "finish the migration" by
#: reinstating it.
#:
#: Read it as a SHARED VOCABULARY, never as an admission gate. FaultMaven
#: answers questions outside these domains — the taxonomy tells the agent when
#: it is speaking outside its expertise, not when to refuse. Being lenient about
#: what gets answered while being precise about what gets investigated is the
#: point; a topic gate built on this constant would defeat it.
#:
#: Grow it in the spec and ``RunbookDomain`` together (and kb-toolkit with
#: them), never by loosening the ingestion gate.
#: Each domain with what it covers. The gloss is load-bearing, not decoration:
#: a bare noun leaves the agent to infer for itself whether a question about a
#: BIOS setting, a Windows service or a Kubernetes scheduler belongs to any of
#: these, and an agent that guesses "no" refuses work it should do — the
#: expensive direction.
#:
#: Glosses name LAYERS and RESPONSIBILITIES, never technologies, because a
#: technology is not a domain. ``kubernetes`` appears in the shipped corpus
#: under compute, security, storage AND networking, and ``aws-ec2`` under two;
#: which vertical a runbook belongs to is decided by what failed, not by what
#: it failed in. The technology is the separate ``service`` field.
_DOMAIN_GLOSSES: Dict[RunbookDomain, str] = {
    RunbookDomain.DATABASE: (
        "relational and non-relational data stores — queries, connections, "
        "replication, locking, indexes, capacity"
    ),
    RunbookDomain.NETWORKING: (
        "how traffic reaches a service — DNS, routing, load balancers, "
        "proxies, service mesh, TLS, reachability"
    ),
    RunbookDomain.COMPUTE: (
        "the machines and what runs on them — hosts, VMs and containers, the "
        "operating system and firmware beneath them (Linux, Windows, BIOS), "
        "and the schedulers that place workloads"
    ),
    RunbookDomain.APPLICATION: (
        "code and the runtimes it runs in — memory, concurrency, framework "
        "behaviour, build and deploy pipelines, infrastructure-as-code"
    ),
    RunbookDomain.SECURITY: (
        "identity, authorization, secrets and certificates — who may do what, "
        "and the credentials that prove it"
    ),
    RunbookDomain.STORAGE: (
        "persistence beneath a workload — volumes, filesystems, object "
        "stores, attachment, capacity, durability"
    ),
    RunbookDomain.MESSAGING: (
        "asynchronous transport between services — queues, topics, brokers, "
        "consumers, backlog and delivery"
    ),
}


def describe_troubleshooting_domains() -> str:
    """The territory as one short clause, where only the names are needed.

    Used where the text is read on every turn and length is a real cost, or
    where the point is what may be CLAIMED rather than how to classify.
    """
    return render_vocabulary(RunbookDomain)


def describe_troubleshooting_scope() -> str:
    """The territory with its glosses, for prompts that must MAP onto it.

    The longer form belongs wherever the agent decides whether a question is
    its kind of work. That decision is a mapping from the user's words to a
    vertical, and a list of seven bare nouns does not support it.
    """
    lines = [f"- {domain.value}: {_DOMAIN_GLOSSES[domain]}" for domain in RunbookDomain]
    return "\n".join(lines)


# ============================================================
# Global-tier authoring policy, query form (#770, #2335)
# ============================================================


def is_global_authoring_allowed(is_platform_admin: bool) -> bool:
    """Whether the caller may author global-scope content: a platform admin
    under a single tenant, nobody under ``TENANT_PROVIDER=multi``. The query
    form of ``domain/global_authoring.py``'s policy; it is also the
    single-tenant operator override of the KB document write policy."""
    from faultmaven.exceptions import AuthorizationError
    from faultmaven.modules.knowledge.domain.global_authoring import (
        ensure_global_authoring_allowed,
    )

    try:
        ensure_global_authoring_allowed(is_platform_admin)
        return True
    except AuthorizationError:
        return False


# ============================================================
# Read-time gate on stored runbook excerpts (#1919)
# ============================================================

#: ``Source.metadata["access"]`` on a knowledge-base source withheld from this
#: viewer. The entry keeps its ``type``, and ``new_this_turn`` where the stored
#: entry had one; its excerpt, title, document id, score and trigger are gone,
#: so a client can say "a runbook you don't have access to". Its runbook key
#: (:data:`RESTRICTED_SOURCE_RUNBOOK_KEY`) also reveals how many distinct
#: runbooks the list withholds and which of its entries share one.
RESTRICTED_SOURCE_ACCESS = "restricted"

#: ``Source.metadata["runbook"]`` on a withheld source, beside ``access`` and
#: nothing else: an ``int`` shared by that list's sections of one runbook (#2824).
RESTRICTED_SOURCE_RUNBOOK_KEY = "runbook"


async def gate_kb_sources(
    source_lists: Sequence[Optional[List["Source"]]],
    *,
    viewer: Any,
    knowledge_service: Optional[IKnowledgeService],
    team_service: Optional[Any],
) -> List[Optional[List["Source"]]]:
    """Each list of stored sources, with every runbook excerpt ``viewer`` may
    not read redacted (owner ruling on #1919, 2026-10-10).

    A turn retrieves with its driver's knowledge, and the excerpts its prompt
    carried are stored on the assistant row as ``sources``. Anyone who can read
    the case can read that row, and need not be able to read every runbook it
    quotes: a teammate on a shared case is not the driver, and a runbook's own
    share can narrow after the fact. So the copies are checked against the
    VIEWER when they are read back, by the knowledge module's one visibility
    rule (:meth:`IKnowledgeService.visible_document_ids`, the batched form of
    the id-addressed document read): global, the viewer's own, or shared to one
    of the viewer's teams. A readable source is returned unchanged; any other
    knowledge-base source is redacted (:data:`RESTRICTED_SOURCE_ACCESS`) to a
    runbook number (:data:`RESTRICTED_SOURCE_RUNBOOK_KEY`): 1, 2, … by first
    appearance among that one list's redacted entries, an id-less entry its own,
    and a function of that order alone: never of the id, another list, or a
    readable entry.

    Fails closed throughout. A knowledge-base source with no ``document_id``
    cannot be checked, so it is redacted. No knowledge service, or a failed
    team lookup, gives a narrower answer, never a wider one. Sources of any
    other type pass unchanged.

    One visibility query for all of ``source_lists`` together, and none when
    they hold no checkable id: a page of messages is one call, not one per
    message or per source. Operator break-glass reads (``/admin/cases``) do not
    call this; they show the stored copy, under their own audit.
    """
    from faultmaven.models.api import SourceType

    def _document_id(source: "Source") -> Optional[str]:
        value = (source.metadata or {}).get("document_id")
        return value if isinstance(value, str) and value else None

    candidate_ids = sorted(
        {
            doc_id
            for sources in source_lists
            for source in sources or []
            if source.type == SourceType.KNOWLEDGE_BASE
            and (doc_id := _document_id(source))
        }
    )
    readable: Set[str] = set()
    if candidate_ids and knowledge_service is not None:
        viewer_id = getattr(viewer, "user_id", None)
        team_ids: List[str] = []
        if team_service is not None and viewer_id:
            try:
                team_ids = list(await team_service.list_all_user_team_ids(viewer_id))
            except Exception:  # noqa: BLE001 - narrower is the safe answer
                team_ids = []
        readable = set(
            await knowledge_service.visible_document_ids(
                candidate_ids, user=viewer, team_ids=team_ids
            )
        )

    def _gate(source: "Source", numbers: Dict[object, int]) -> "Source":
        if source.type != SourceType.KNOWLEDGE_BASE:
            return source
        doc_id = _document_id(source)
        if doc_id in readable:
            return source
        # An id-less entry cannot be tied to another, so it keys on itself.
        number = numbers.setdefault(
            doc_id if doc_id is not None else object(), len(numbers) + 1
        )
        return source.__class__(
            type=SourceType.KNOWLEDGE_BASE,
            content="",
            metadata={
                "access": RESTRICTED_SOURCE_ACCESS,
                RESTRICTED_SOURCE_RUNBOOK_KEY: number,
            },
            new_this_turn=source.new_this_turn,
        )

    def _gate_list(sources: List["Source"]) -> List["Source"]:
        numbers: Dict[object, int] = {}  # this list's own: never shared
        return [_gate(source, numbers) for source in sources]

    return [
        None if sources is None else _gate_list(sources) for sources in source_lists
    ]
