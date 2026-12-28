"""Knowledge Service Refactored Module - Phase 3.3

Purpose: Interface-based knowledge service using dependency injection

This refactored service implements clean architecture principles by depending
on interfaces rather than concrete implementations, enabling better testability
and flexibility in the knowledge management system.

Core Responsibilities:
- Knowledge document management via interfaces
- Semantic search operations using IKnowledgeVectorStore
- Runbook body security checks (a body holding a credential is refused, never
  rewritten, #2012) and title and query sanitization via ISanitizer
- Distributed tracing via ITracer

Key Improvements over Original:
- Interface-based dependency injection
- Cleaner separation of concerns
- Better error handling and validation
- Improved testability through mocking interfaces
- Standardized tracing and logging patterns
"""

import asyncio
import logging
import re
import time
import unicodedata
from datetime import datetime, timezone
from itertools import islice
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Optional,
    Sequence,
    Set,
)

import anyio
from sqlalchemy.exc import IntegrityError

if TYPE_CHECKING:
    # Type-only import; the runtime import stays lazy inside ingest_runbook
    # to avoid the service↔persistence cycle. This satisfies the forward-ref
    # annotation on ``verification_level`` for ruff/mypy without importing at
    # module load.
    from sqlalchemy.ext.asyncio import AsyncSession

    from faultmaven.infrastructure.index_slot import IndexTicket
    from faultmaven.modules.knowledge.domain.models.knowledge_item import (
        VerificationLevel,
    )

from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
from faultmaven.config.tenant_context import (
    get_current_billing_organization_id,
    usable_tenant_id,
    writable_enterprise_id,
)
from faultmaven.exceptions import ValidationException
from faultmaven.infrastructure.knowledge.admission import chunk_id, chunk_parent_id
from faultmaven.infrastructure.knowledge.knowledge_vector_store import (
    KB_COLLECTION,
)
from faultmaven.infrastructure.observability.tracing import register_trace_names
from faultmaven.models import KnowledgeBaseDocument, SearchResult
from faultmaven.models.exceptions import (
    KNOWLEDGE_STORE_UNAVAILABLE,
    EmbedderUnavailable,
    IndexAdmissionRefused,
    KnowledgeBaseError,
    KnowledgeQueryTooLong,
    is_knowledge_store_unavailable,
)
from faultmaven.models.interfaces import (
    KB_QUERY_MAX_CHARS,
    IKnowledgeVectorStore,
    ILLMProvider,
    ISanitizer,
    ITracer,
)
from faultmaven.models.vector_metadata import VectorMetadata
from faultmaven.modules.knowledge.contracts import IConversionTraceEraser
from faultmaven.modules.knowledge.domain.item_title import (
    require_title_fits,
    sanitize_item_title,
)
from faultmaven.modules.knowledge.domain.request_receipts import (
    KbReceiptKey,
    KbRequestReceipt,
    add_receipt,
    read_receipt,
)
from faultmaven.modules.knowledge.domain.services.conversion_service.draft_retirement import (
    discard_drafts_naming_item,
)
from faultmaven.modules.knowledge.domain.services.runbook_gate import (
    SYSTEM_GATE_PRINCIPAL,
    SecurityAnswer,
    aenforce_runbook_quality,
    aenforce_runbook_security,
)
from faultmaven.modules.knowledge.domain.trace_purge import (
    TRACE_ERASER_NOT_WIRED,
    TracePurge,
    conversions_naming_item,
)
from faultmaven.modules.knowledge.domain.write_scope import (
    metadata_scope_floor,
    require_write_scope,
)
from faultmaven.modules.knowledge.draft_content import (
    ensure_draft_content_within_bound,
)
from faultmaven.modules.knowledge.exceptions import (
    GateUnavailable,
    IngestNotRecorded,
    IngestOutcomeUnknown,
    KbReceiptExistsError,
    RunbookQualityError,
)
from faultmaven.utils.exception_name import (
    exception_class_name,
    exception_log_name,
)
from faultmaven.utils.line_endings import normalize_line_endings
from faultmaven.utils.serialization import decode_json_blob, to_json_compatible
from faultmaven.utils.text_fold import fold_text, folded_span_in

logger = logging.getLogger(__name__)

# The names this module opens ``self._tracer.trace`` with.
register_trace_names(
    "knowledge_service_search",
    "knowledge_vector_search",
    "knowledge_service_delete_document",
    "knowledge_service_get_statistics",
)

#: What a failed authored ingest's cleanup found (``_delete_knowledge_item_row``).
_DELETED, _COMPLETED, _ABSENT = "deleted", "completed", "absent"


class _CommitState:
    """Whether an authored ingest's completing COMMIT has been issued (#2396).

    Set just before the COMMIT: a failure from then on (the COMMIT, or its
    session's exit after it) may have landed, and the cleanup decides what the
    caller is told. One before it (the flip, the share, ``record``, a session
    that never opened) landed nothing, and is re-raised as itself.
    """

    issued = False


def _arrived_cancelled(failure: BaseException) -> bool:
    """Whether ``failure`` is a cancellation (#2396). A bare
    ``CancelledError`` always is. One on its ``__cause__``/``__context__``
    chain counts only while the current task is being cancelled
    (``cancelling() > 0``): a close or a rollback that raises while a
    cancellation propagates replaces it, keeping it as ``__context__``, but
    ``asyncio.timeout()`` and ``wait_for()`` chain the ``CancelledError`` they
    turned into a ``TimeoutError`` with no cancellation pending, and that
    failure is an exception."""
    if isinstance(failure, asyncio.CancelledError):
        return True
    task = asyncio.current_task()
    if task is None or task.cancelling() == 0:
        return False
    pending: List[Optional[BaseException]] = [failure]
    seen: Set[int] = set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        if isinstance(current, asyncio.CancelledError):
            return True
        seen.add(id(current))
        pending += [current.__cause__, current.__context__]
    return False


def _read_total_chunks(chunk_metadata: Optional[Dict[str, Any]]) -> Optional[int]:
    """How many chunks this hit's parent document was split into, or None.

    Returns None rather than a guess whenever the stamp is missing or unusable —
    the seeder's corroboration guard reads None as "unknown" and applies its full
    threshold, so a bad parse must never be able to masquerade as a small
    document and wave a runbook through.
    """
    if not chunk_metadata:
        return None
    raw = chunk_metadata.get("total_chunks")
    try:
        total = int(raw)
    except (TypeError, ValueError):
        return None
    return total if total > 0 else None


def _read_tags(
    result: Dict[str, Any], chunk_metadata: Optional[Dict[str, Any]]
) -> List[str]:
    """Tags for a hit, from wherever they actually are.

    ChromaDB metadata values must be scalars, so the write path joins the tag
    list into one comma-separated string; reading it back as a list is this
    function's whole job. Returns ``[]`` for an absent or unparseable value —
    tags are a display and filtering aid, never an admission input, so an empty
    list is a safe answer and an exception is not.
    """
    raw = result.get("tags")
    if raw is None and chunk_metadata:
        raw = chunk_metadata.get("tags")
    if isinstance(raw, str):
        return [t.strip() for t in raw.split(",") if t.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(t).strip() for t in raw if str(t).strip()]
    return []


def build_kb_scope_filter(
    owner_id: Optional[str],
    shared_ids: Optional[List[str]] = None,
    *,
    enterprise_id: Optional[str],
    refuse_unusable: bool = False,
) -> Dict[str, Any]:
    """Build a vector-store ``where`` filter for the KB items a principal may read.

    The visible-id allowlist (ADR-011 D3): ``global`` ∪ items the principal
    ``owns`` ∪ items ``shared to any of the principal's teams``, as a ChromaDB
    ``$or`` (or the bare single arm when only global applies). Every arm carries
    the tenant conjunct (#1775), so the stamp constrains all three and is never
    a fourth way in. With ``E`` the caller's usable enterprise:

    - ``scope == "global"`` and ``enterprise_id`` ∈ {E, the platform value} —
      the platform corpus, which ``kb_seed`` and the single-tenant writers stamp
      with ``STANDALONE_ENTERPRISE_ID`` (an ``$in`` of one when E is that value).
    - ``owner_id == owner_id`` and ``enterprise_id == E`` — the principal's own
      items, any scope (an author always sees their own). Vector metadata tags
      only the immutable floor (personal/global) + owner, never team, so this
      arm is unshare-proof.
    - ``parent_document_id ∈ shared_ids`` and ``enterprise_id == E`` — items
      shared to one of the principal's teams. ``shared_ids``
      (``knowledge_items.item_id`` values) is resolved in SQL from the
      ``resource_shares`` table by the caller, the single source of truth for
      team visibility; the conjunct is the vector layer's own check behind it.
      Omitted when empty (ChromaDB rejects an empty ``$in``).

    ``enterprise_id`` is resolved through ``usable_tenant_id``, the predicate
    ``resolve_shared_kb_ids`` uses. With none usable (``None``, or the
    Standalone sentinel under ``TENANT_PROVIDER=multi``) the filter is the
    platform tier alone — global chunks stamped with the platform value — and
    the owner and shared arms are omitted: the KB pre-fetch and
    ``POST /knowledge/search`` narrow. The callers whose empty answer is a
    claim — the runbook dedup (report route and engine), the knowledge-base
    question lookup and ``kb_qa`` — check ``usable_tenant_id`` themselves before
    they ask for a scope, and refuse, skip or answer "cannot check" (#944).
    ``refuse_unusable`` is the backstop behind those checks (the report route's
    service sets it after its own refusal, ``case_retrieval_scope`` under
    ``raise_on_failure``): it raises ``RuntimeError`` rather than return the
    platform tier.

    A chunk with no ``enterprise_id`` matches no arm, so it is served to no one.
    """
    tenant_id = usable_tenant_id(enterprise_id)
    if tenant_id is None:
        if refuse_unusable:
            raise RuntimeError(
                "build_kb_scope_filter: no usable enterprise for the KB read "
                "scope; refusing to search the platform tier alone in place of "
                "the principal's knowledge"
            )
        return {
            "$and": [{"scope": "global"}, {"enterprise_id": STANDALONE_ENTERPRISE_ID}]
        }
    global_tenants = [tenant_id]
    if tenant_id != STANDALONE_ENTERPRISE_ID:
        global_tenants.append(STANDALONE_ENTERPRISE_ID)
    arms: List[Dict[str, Any]] = [
        {"$and": [{"scope": "global"}, {"enterprise_id": {"$in": global_tenants}}]}
    ]
    if owner_id:
        arms.append({"$and": [{"owner_id": owner_id}, {"enterprise_id": tenant_id}]})
    if shared_ids:
        arms.append(
            {
                "$and": [
                    {"parent_document_id": {"$in": list(shared_ids)}},
                    {"enterprise_id": tenant_id},
                ]
            }
        )
    return {"$or": arms} if len(arms) > 1 else arms[0]


def _row_matches(
    category: Optional[str],
    tags: Optional[List[str]],
    row_category: Optional[str],
    row_tags: List[str],
) -> bool:
    """Whether a ``knowledge_items`` row passes a search's ``category`` (equal)
    and ``tags`` (holds one of them): both search routes read the row so."""
    if tags and not any(t in row_tags for t in tags):
        return False
    return not category or (row_category or "") == category


def _priority_order(priority: Optional[str]) -> int:
    """A row's place under ``rank_by="priority"``: high, medium, then the rest."""
    return {"high": -1, "medium": 0}.get(priority or "", 1)


def _reported_category(category: Optional[str], document_type: str) -> str:
    """The category a search result reports: its row's, else its type."""
    return category or document_type


def _reported_priority(priority: Optional[str]) -> str:
    """The priority a search result reports: its row's, else ``normal``."""
    return priority or "normal"


def _semantic_result(
    hit: Dict[str, Any], row: Optional[Any], may_read_content: bool
) -> Dict[str, Any]:
    """One ``search_documents`` result: the chunk's text and score, and its
    row's category, tags and priority as the full-text route reports them."""
    from faultmaven.api.v1.utils.parsing import normalize_tags_field

    meta = hit.get("metadata") or {}
    document_type = meta.get("document_type", "runbook")
    return {
        "document_id": chunk_parent_id(hit.get("id"), meta),
        "content": hit.get("content", "")[:200] + "..." if may_read_content else "",
        "metadata": {
            "title": meta.get("title", "Untitled"),
            "document_type": document_type,
            "category": _reported_category(
                getattr(row, "category", None), document_type
            ),
            "tags": normalize_tags_field(
                row.tags if row is not None else meta.get("tags", [])
            ),
            "priority": _reported_priority(getattr(row, "priority", None)),
        },
        "similarity_score": hit.get("score", 0.0),
    }


async def resolve_shared_kb_ids(
    share_repository: Optional[Any],
    team_ids: Optional[List[str]],
    enterprise_id: Optional[str],
) -> List[str]:
    """Resolve the ``knowledge_item`` ids shared to any of ``team_ids``.

    The team arm of the visible-id allowlist (ADR-011 D3). Returns ``[]`` when
    there is no share repository (e.g. an in-memory fallback), the principal
    belongs to no teams, or no enterprise is in hand — retrieval then
    collapses to ``personal ∪ global``, which is the fail-closed outcome: the
    two remaining arms are keyed on the caller's own ids.

    ``enterprise_id`` is the tenant the share row must itself be stamped
    with, matching the inventory clause's share sub-select. It is resolved
    through ``usable_tenant_id`` rather than used raw, because both callers hand
    over a value that can be the Standalone sentinel under
    ``TENANT_PROVIDER=multi`` — ``MilestoneEngine`` passes ``case.enterprise_id``,
    which ``CaseService.create_case`` stamps from the *total*
    ``get_current_enterprise_id``, and ``KnowledgeService.search_documents`` passes the
    requester's claim. Under multi the sentinel is not a tenant, so it must
    collapse the arm here rather than become the SQL predicate; under ``single``
    it is the deployment's one legitimate tenant and passes unchanged. This is
    the same decision ``require_actor_enterprise`` refuses on and the case
    read-allowlist arms degrade on — one predicate, three call sites.
    """
    tenant_id = usable_tenant_id(enterprise_id)
    if not share_repository or not team_ids or not tenant_id:
        return []
    return await share_repository.list_resource_ids(
        resource_type="knowledge_item",
        scope_type="team",
        scope_ids=list(team_ids),
        enterprise_id=tenant_id,
    )


# Relative weight of a title hit vs a body hit in the lexical search that backs
# ``POST /documents/search`` (#1288). They sum to 1.0, so the combined score
# shares the 0..1 scale the API's ``similarity_threshold`` declares. Title is
# weighted higher because it is the stronger signal, but a body-only hit still
# scores well above zero — matching content is the whole point of the endpoint.
_TITLE_MATCH_WEIGHT = 0.7
_CONTENT_MATCH_WEIGHT = 0.3

# How much of the body to return around a hit.
_EXCERPT_RADIUS = 120

# Upper bound on the documents whose BODY this scorer will tokenize for one
# request. The pre-#1288 endpoint read at most 500 inventory rows and scored
# only their titles; scoring content without a ceiling would tokenize the whole
# visible knowledge base per call, on a route an unauthenticated caller can
# reach. Kept at the same 500 so the bound is no looser than what it replaced.
_MAX_SCORED_DOCUMENTS = 500

#: The most ids one narrowed KB search sends in its ``$in``: far under SQLite's
#: 32,766 bound variables, and about 40 KB of request body at a 36-character id.
_NARROW_BATCH_IDS = 1000

# Matching is on WORD boundaries, not substrings. The first cut of this used
# ``word in field_lower``, which scored a document because a query's one-letter
# word was a substring of an unrelated one: the query "how to fix a disk issue"
# scored 0.1667 against "Kafka rebalance loop" on the strength of the ``a`` in
# "Kafka", and the single-character query "a" scored 0.7 against it via the
# verbatim branch below. Both contradicted the endpoint's own published text —
# "``timeout`` finds documents containing that token" and "documents matching
# neither field are not returned" — and with the default threshold the endpoint
# went back to answering every query with the whole visible inventory, which is
# the defect #1288 was opened about.
#
# A word is a ``\w+`` run that also continues through the Mn and Mc marks
# written inside words in Indic and NFD text, which ``\w`` leaves out (#3157).
# Every other character separates words as on ``main``: Me marks, ZWNJ/ZWJ,
# variation selectors, and the marks of the scripts Unicode's line breaking
# leaves to dictionary segmentation (Line_Break=SA), whose words are not spaced.
# Those are named by Unicode block below. ASCII text keeps ``main``'s pattern.
_NOT_WORD_MARK_BLOCKS = (
    (0x0E00, 0x0EFF),  # Thai, Lao
    (0x1000, 0x109F),  # Myanmar
    (0x1780, 0x17FF),  # Khmer
    (0x1950, 0x19DF),  # Tai Le, New Tai Lue
    (0x1A20, 0x1AAF),  # Tai Tham
    (0xA9E0, 0xA9FF),  # Myanmar Extended-B
    (0xAA60, 0xAADF),  # Myanmar Extended-A, Tai Viet
    (0x11700, 0x1174F),  # Ahom
    (0xFE00, 0xFE0F),  # Variation Selectors
    (0xE0100, 0xE01EF),  # Variation Selectors Supplement
)
# Planes 0-1 hold every mark but the Variation Selectors Supplement's (a test
# compares this with a full scan): 0.03-0.04 s at import.
_WORD_MARKS = "".join(
    char
    for char in map(chr, range(0x20000))
    if unicodedata.category(char) in ("Mn", "Mc")
    and not any(low <= ord(char) <= high for low, high in _NOT_WORD_MARK_BLOCKS)
)


def _class_ranges(chars: str) -> str:
    """``chars``, in code-point order, as the ranges of a regex class."""
    runs: List[List[str]] = []
    for char in chars:
        if runs and ord(char) == ord(runs[-1][1]) + 1:
            runs[-1][1] = char
        else:
            runs.append([char, char])
    return "".join(f"{low}-{high}" for low, high in runs)


_MAIN_TOKEN_RE = re.compile(r"\w+")
_TOKEN_RE = re.compile(rf"\w[\w{_class_ranges(_WORD_MARKS)}]*")


def _token_re(lowered: str) -> "re.Pattern[str]":
    """The word pattern for ``lowered``: ``main``'s for ASCII text."""
    return _MAIN_TOKEN_RE if lowered.isascii() else _TOKEN_RE


def _may_read_document_content(user: Any) -> bool:
    """Whether this caller may be handed runbook BODY text by a search.

    Both knowledge search endpoints are optional-auth, so an unauthenticated
    caller reaches them and — via ``_inventory_visibility_clause`` / the vector
    scope filter — sees the global platform tier. That governs WHICH documents
    are visible; it says nothing about how much of one may be returned.

    The project already answers that separately: ``GET /documents/{id}``, the
    canonical "read this document's body", requires authentication (#867). A
    search that hands an anonymous caller an excerpt of the same body routes
    around that gate, so search results carry titles and metadata for everyone
    and body text only for callers who could have read the document directly.

    #1288 introduced that exposure on ``POST /documents/search`` by populating
    a ``content`` field that had always been ``""``; the check is applied on
    the vector arm of ``POST /knowledge/search`` too, which had been returning
    200 characters of chunk text to anonymous callers before this change. Both
    arms share the rule so the answer cannot depend on whether a vector store
    happens to be bound.
    """
    return bool(user is not None and getattr(user, "user_id", None))


def _tokenize(text: str) -> List[str]:
    """Folded word tokens (``fold_text``), the same way for queries and fields."""
    folded = fold_text(text)
    return _token_re(folded).findall(folded)


def _padded(tokens: List[str]) -> str:
    """``tokens`` joined by spaces, one more at each end. A token holds no
    space, so one padded join is in another exactly where its tokens stand
    consecutively in the other's."""
    return f" {' '.join(tokens)} "


def _contains_phrase(field_tokens: List[str], query_tokens: List[str]) -> bool:
    """Whether the query's tokens appear consecutively in the field's.

    One substring search over the ``_padded`` joins, linear in the field
    (#3116 B5b)."""
    if not query_tokens or len(query_tokens) > len(field_tokens):
        return False
    return _padded(query_tokens) in _padded(field_tokens)


def _score_field_match(query_tokens: List[str], field: str) -> float:
    """Lexical match of a query against one field, in 0..1.

    1.0 when the query's tokens appear consecutively (a verbatim phrase, modulo
    punctuation), else the fraction of the query's DISTINCT tokens present.
    """
    if not field or not query_tokens:
        return 0.0
    field_tokens = _tokenize(field)
    if not field_tokens:
        return 0.0
    if _contains_phrase(field_tokens, query_tokens):
        return 1.0
    present = set(field_tokens)
    distinct = list(dict.fromkeys(query_tokens))
    hits = sum(1 for token in distinct if token in present)
    return hits / len(distinct)


def _score_text_match(query_tokens: List[str], title: str, content: str) -> float:
    """Combined title+content lexical relevance, in 0..1.

    Monotone in both fields, so a document matching title *and* body outranks
    one matching either alone.
    """
    title_score = _score_field_match(query_tokens, title)
    content_score = _score_field_match(query_tokens, content)
    return _TITLE_MATCH_WEIGHT * title_score + _CONTENT_MATCH_WEIGHT * content_score


def _match_excerpt(query_tokens: List[str], content: str) -> str:
    """A short body excerpt around the query, for the search result card.

    Anchors on the whole query phrase where ``_phrase_position`` finds it: the
    scorer's phrase, else one whose last word continues. Otherwise anchors on
    the first query TOKEN present — a multi-word query rarely appears as a
    phrase, so anchoring only on the full phrase returned the head of the
    document for the common case (the endpoint's own documented example,
    "PostgreSQL connection timeout", never occurs as one). The anchored length
    is the space-joined phrase's, so words standing far apart do not lengthen
    the excerpt. Falls back to the head only when no token occurs at all, which
    is what a title-only match looks like. The match is found in
    ``fold_text(content)`` and the excerpt is cut around it in ``content``,
    whose offsets differ when ``İ`` lowers to two characters (#3154) or the fold
    changes more than case (#3160).
    """
    if not content or not query_tokens:
        return ""

    lowered = fold_text(content)
    position = -1
    matched_len = 0

    if len(query_tokens) > 1:
        position = _phrase_position(lowered, query_tokens)
        matched_len = len(" ".join(query_tokens))

    if position < 0:
        # The first query token that is one of the content's words, found with
        # one regex run, not one per absent token (#3116 B5b); its position is
        # that of the first of the content's words equal to it.
        words = set(_token_re(lowered).findall(lowered))
        token = next((t for t in query_tokens if t in words), None)
        if token is not None:
            position, matched_len = _token_position(lowered, token), len(token)

    if position < 0:
        excerpt = content[: _EXCERPT_RADIUS * 2].strip()
        return f"{excerpt}..." if len(content) > _EXCERPT_RADIUS * 2 else excerpt

    if lowered != content.lower():
        # The fold changed more than case (content not in NFC, or lowercase
        # that NFC composes): ``folded_span_in`` maps the match in one pass.
        position, end_at = folded_span_in(content, position, position + matched_len)
        matched_len = end_at - position
    elif len(lowered) > len(content):
        # The match indexes ``lowered``, and can hold the U+0307 of an ``İ``'s
        # two-character lowercase, so its length there can exceed its length in
        # ``content``: one walk over ``content``'s own characters maps its start
        # and its end, each to the first index at or past it.
        match_start, match_end = -1, position + matched_len
        end_at, lowered_at = len(content), 0
        for index, char in enumerate(content):
            if match_start < 0 and lowered_at >= position:
                match_start = index
            if lowered_at >= match_end:
                end_at = index
                break
            lowered_at += len(char.lower())
        position, matched_len = match_start, end_at - match_start

    start = max(0, position - _EXCERPT_RADIUS)
    end = min(len(content), position + matched_len + _EXCERPT_RADIUS)
    excerpt = content[start:end].strip()
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(content) else ""
    return f"{prefix}{excerpt}{suffix}"


def _phrase_position(folded: str, query_tokens: List[str]) -> int:
    """Offset of the first place ``query_tokens`` are consecutive words of
    ``folded``, as ``_contains_phrase`` counts them; where they never are, of the
    first place they are but for a last word that continues (``timeouts``); else
    -1. Linear in ``folded``. The spaces before a hit in the ``_padded`` words
    are the number of words before it."""
    token_re = _token_re(folded)
    words = _padded(token_re.findall(folded))
    phrase = _padded(query_tokens)
    hit = words.find(phrase)
    if hit < 0:
        # Without its closing space, the last word may continue.
        hit = words.find(phrase[:-1])
    if hit < 0:
        return -1
    matches = token_re.finditer(folded)
    return next(islice(matches, words.count(" ", 0, hit), None)).start()


def _token_position(folded: str, token: str) -> int:
    """Offset of the first of ``folded``'s words that equals ``token``, or -1:
    the words ``_tokenize`` finds, so the two agree by construction (#3157).
    ``folded`` is text already through ``fold_text``."""
    matches = _token_re(folded).finditer(folded)
    return next((m.start() for m in matches if m.group() == token), -1)


def _cut_to_query_limit(query: str) -> str:
    """``query`` within ``KB_QUERY_MAX_CHARS``, cut back to the last whitespace
    at or before it so no word or redaction placeholder is split; a hard cut
    when that leaves nothing. The sanitizer's placeholders can lengthen a caller's
    bounded query past the limit (#3116 B1)."""
    if len(query) <= KB_QUERY_MAX_CHARS:
        return query
    head = query[: KB_QUERY_MAX_CHARS + 1]
    space = max(head.rfind(c) for c in " \t\r\n")
    cut = (head[:space].rstrip() if space > 0 else "") or query[:KB_QUERY_MAX_CHARS]
    logger.debug(
        f"KB query cut to the limit: query_len={len(query)} cut_len={len(cut)}"
    )
    return cut


class KnowledgeService:
    """Knowledge service using interface dependencies"""

    def __init__(
        self,
        sanitizer: ISanitizer,
        tracer: ITracer,
        vector_store: Optional[IKnowledgeVectorStore] = None,
        redis_client: Optional[object] = None,
        settings: Optional[Any] = None,
        llm_provider: Optional[
            ILLMProvider
        ] = None,  # Enhanced: LLM for intelligent processing
        *,
        db_session_factory: Any,
        share_repository: Optional[Any] = None,
        trace_eraser: Optional[IConversionTraceEraser] = TRACE_ERASER_NOT_WIRED,
    ):
        """
        Initialize with interface dependencies for better testability

        Args:
            sanitizer: Interface for data sanitization (PII redaction)
            tracer: Interface for distributed tracing
            vector_store: Optional KB vector store (``IKnowledgeVectorStore``)
            redis_client: Optional Redis client for metadata storage
            settings: Configuration settings for the service
            llm_provider: Optional LLM for intelligent query processing
            db_session_factory: Async session factory. REQUIRED and keyword-only.
                ``knowledge_items`` is the relational source of truth for the
                published inventory, so a service without a session factory has
                no working read or write path — it is not a degraded service,
                it is a broken one. Omitting it is a ``TypeError`` and passing
                ``None`` is a ``ValueError``, both at construction rather than
                an empty KB in production (#894/#899). Keyword-only because
                this signature's positional tail has already shifted once
                (#894).
            trace_eraser: Purges a conversion's LLM traces when a document it
                published is deleted (#2575). ``None`` where no trace backend is
                configured, so nothing recorded one. Left out, every delete that
                needs a purge fails (``TRACE_ERASER_NOT_WIRED``).

        Raises:
            ValueError: if ``db_session_factory`` is None.
        """
        # Rejecting the VALUE, not just the omission. #894 was a None default
        # that the container never overrode, so None is the shape this class
        # actually failed in — and with the per-path guards gone it is now the
        # worse failure: every call raises TypeError inside a `try`, which the
        # broad handlers below turn back into an empty page or a None the KB
        # cause seeder reads as "prose-only source, nothing to seed". Exactly
        # the silent degradation this contract exists to remove.
        if db_session_factory is None:
            raise ValueError(
                "KnowledgeService requires a db_session_factory; None is not a "
                "valid session source. Every KB read and write path needs it, "
                "and it is what binds the RLS tenant scope per transaction."
            )

        self._sanitizer = sanitizer
        self._tracer = tracer
        self._vector_store = vector_store
        self._redis = redis_client
        self._settings = settings
        self._db_session_factory = db_session_factory
        # Source of truth for team visibility (ADR-013 §D4). Used to create share
        # rows on team publish and to resolve the shared-id read allowlist. May be
        # None (e.g. minimal/test wiring) — team sharing then no-ops.
        self._share_repo = share_repository
        self._trace_eraser = trace_eraser

        # Enhanced capabilities
        self._llm = llm_provider

    async def search_knowledge(
        self,
        query: str,
        limit: int = 10,
        filters: Optional[Dict[str, Any]] = None,
        min_score: Optional[float] = None,
    ) -> List[SearchResult]:
        """Search the knowledge base through the store's hybrid pipeline (the
        investigation pre-fetch's door), row-checked by
        :meth:`admitted_generations` before the store's top-k cut (#2397).

        Args:
            query: Search query text
            limit: Maximum number of results to return
            filters: The read scope (``build_kb_scope_filter``); the platform
                tier alone when omitted.
            min_score: Minimum raw cosine a hit must carry, applied by the
                store before its top-k cut: results are ordered by the
                reranker's blend, so a caller's own post-filter would thin its
                window from the middle.

        Returns:
            List of SearchResult models

        Raises:
            ValueError: If query is empty or invalid
            KnowledgeQueryTooLong: ``query`` is longer than
                ``KB_QUERY_MAX_CHARS``, refused before the sanitizer runs.
            KnowledgeBaseError: The store or the admission check could not
                run; never an empty result.
        """
        with self._tracer.trace("knowledge_service_search"):
            logger.debug(f"Searching knowledge base: query_len={len(query or '')}")

            # Validate and sanitize query
            if not query or not query.strip():
                raise ValueError("Query cannot be empty")
            # Refused raw, not cut: a cut could split a secret before the
            # sanitizer reads it. Every caller sends at most 1,000 (#3116 B3).
            if len(query) > KB_QUERY_MAX_CHARS:
                raise KnowledgeQueryTooLong(len(query), KB_QUERY_MAX_CHARS)

            sanitized_query = _cut_to_query_limit(
                await self._sanitizer.asanitize(query)
            )

            try:
                # Search via vector store interface if available
                if self._vector_store:
                    with self._tracer.trace("knowledge_vector_search"):
                        # No filter from the caller: the platform tier alone,
                        # narrower than any caller's scope.
                        effective_filters = filters or build_kb_scope_filter(
                            None, enterprise_id=None
                        )
                        results = await self._vector_store.hybrid_search(
                            collection_name=KB_COLLECTION,
                            query=sanitized_query,
                            k=limit,
                            where=effective_filters,
                            min_score=min_score,
                            admit=self.admitted_generations,
                        )

                    # Convert to SearchResult models
                    search_results = []
                    for result in results:
                        result_meta = result.get("metadata") or {}
                        # The knowledge_items row the hit belongs to, by the
                        # rule its admission used.
                        parent_document_id = chunk_parent_id(
                            result.get("id"), result_meta
                        )
                        # Title, type and tags live in the CHUNK METADATA — the
                        # vector store's formatted hit carries only
                        # id/content/metadata/score, so reading them off the top
                        # level meant every hit came back titled "Untitled",
                        # typed "general" and untagged. That reached the model:
                        # `case.kb_context` stores `r.title`, and the prompt
                        # renders it as "MATCH 1: Untitled", so the LLM was shown
                        # runbook prose with no way to tell which runbook it was
                        # reading or to cite it back. Top level is still
                        # preferred, so a store that does supply these wins.
                        search_result = SearchResult(
                            document_id=result.get(
                                "document_id", result.get("id", "unknown")
                            ),
                            title=(
                                result.get("title")
                                or result_meta.get("title")
                                or "Untitled"
                            ),
                            document_type=(
                                result.get("document_type")
                                or result_meta.get("document_type")
                                or "general"
                            ),
                            tags=_read_tags(result, result_meta),
                            score=result.get("score", 0.0),
                            snippet=result.get("snippet", result.get("content", ""))[
                                :200
                            ]
                            + "...",
                            content=result.get("content") or None,
                            parent_document_id=parent_document_id,
                            total_chunks=_read_total_chunks(result_meta),
                            rerank_score=result.get("rerank_score"),
                        )
                        search_results.append(search_result)

                    logger.info(
                        f"Found {len(search_results)} results for query: "
                        f"query_len={len(query)}"
                    )
                    return search_results
                else:
                    # No store is a search that did not run, not one that found
                    # nothing — the contract above: "never an empty result". A
                    # caller reporting what the knowledge base holds (the
                    # question lookup) must not read it as a miss.
                    raise KnowledgeBaseError(
                        "No knowledge vector store is configured",
                        error_code=KNOWLEDGE_STORE_UNAVAILABLE,
                    )

            except Exception as e:
                # A deployment without a store is not a failed search: every
                # turn would log it as one.
                if not is_knowledge_store_unavailable(e):
                    logger.error(f"Search failed: {exception_log_name(e)}")
                raise

    async def delete_document(self, document_id: str) -> Dict[str, Any]:
        """Remove a published runbook from the inventory (provenance-gated).

        Semantics depend on provenance (see ``is_builtin_item_id``):

        - **Built-in** (``kb_<12 hex>``) → **unpublish**: a SQL-only flip of
          ``is_published`` to false. No vector call: no KB door admits a chunk
          whose row is unpublished (:meth:`admitted_generations`, #2397), and
          ``kb_init._reconcile_vectors`` collects an unpublished built-in's
          vectors at the next pack-loading bootstrap. The row is kept because
          the pack would resurrect a hard delete anyway.
        - **Authored** (UUID / ``kb_<16 hex>``) → **hard delete**: purge the
          LLM traces of the conversions its drafts came from, drop the
          ``knowledge_items`` row, discard the drafts that published it (their
          text kept, their slots freed, #2369), then remove its vectors best
          effort.

        **Invariant (#1966, #2397): a document reported removed has no chunk
        retrievable through a KB door** — the push, ``kb_qa``,
        ``search_documents`` and dedup — now or after any later restart,
        reconcile, repair or kb_seed run, whatever happened to its vectors.
        Every door admits a chunk only when its parent's row is complete and
        published at query time, and the row change commits before this
        returns success. An excerpt a case's prompt already carries
        (``case.kb_context``) stays there until that case's next KB fetch.

        **What a restart (or kb_seed run) does to a removed document:**

        - An unpublished built-in STAYS unpublished. The pack skip compares
          the pack's content hash with the hash stamped on the row when the
          pack last ingested it (``metadata.pack_content_hash``), not with the
          row's current content, so an operator's edit is never mistaken for a
          new pack version. The repair pass never re-embeds an unpublished row,
          and the reconcile pass deletes its vectors. Only a NEW pack version
          of that runbook republishes it: a shipped update is a new document.
          A change of the chunks or fields alone (``metadata.pack_digest``,
          #2244) re-ingests only a published, unedited row.
        - A deleted authored document has no row, so nothing re-indexes it
          (repair works from rows) and no door admits a chunk under its id. A
          chunk the best-effort delete below left behind, or a repair or
          update wrote meanwhile, is inert: collected by the authored-orphan
          sweep where an operator arms it.

        The order:

        0. An authored document's LLM traces (#2575), before any row changes
           and with no transaction open: :meth:`_erase_conversion_traces`. A
           trace backend that cannot be reached raises, and the document is
           untouched. A runbook from a template, a scan or a direct upload
           made no model call and erases nothing.
        1. The row change, in one transaction: a ``DELETE``, or a targeted
           ``UPDATE ... SET is_published = false`` that writes no other column
           but ``updated_at`` (so it cannot revert a concurrent committed
           edit). Ahead of a ``DELETE``, in the same transaction, the item row
           is locked and the drafts naming it are discarded
           (``discard_drafts_naming_item``, #2369): their key to it is ``ON
           DELETE SET NULL``, so after the ``DELETE`` none names it, and a
           verified draft naming nothing would stay listed. The lock waits for
           a draft another transaction is still linking to the item. Zero rows
           matched — absent, deleted concurrently, or refused by an RLS write
           policy (a tenant session against a platform-tier row under multi,
           #770) — rolls back and reports not-removed WITHOUT touching the
           vector store. The shared ChromaDB collection holds every tenant's
           chunks, so a vector delete is only ever issued for a row this
           session proved it may change.
        2. Commit. A commit that fails raises (``RuntimeError``) and touches no
           vector; if it landed regardless, the document is gone and its
           vectors are unadmitted, never served.
        3. An authored document's vectors, best effort, after the commit and
           outside any transaction (so the SQLite writer lock is never held
           across a ChromaDB call). A failure, a timeout included, is logged
           with the id and never raised: the chunks it leaves are never
           served. A cancellation here is logged and re-raised; the delete has
           committed.
        4. Team share rows, after the commit and best effort. A share row for
           a resource with no row grants nothing (visibility is computed from
           rows), so a failure here is logged and the delete still succeeds.
           Unpublish keeps the row, so keeps its shares.

        Returns ``{success, document_id, action}`` where action is
        "unpublished" or "deleted", or ``{success: False, error}`` when the
        document is absent or no row matched.

        Raises:
            ValueError: empty ``document_id``.
            RuntimeError: any failure up to and including the commit, the
                trace purge's included.
        """
        return await self._delete_document(document_id, TracePurge(self._trace_eraser))

    async def _delete_document(
        self, document_id: str, purge: TracePurge
    ) -> Dict[str, Any]:
        """:meth:`delete_document`, its trace erases made through ``purge``."""
        with self._tracer.trace("knowledge_service_delete_document"):
            if not document_id or not document_id.strip():
                raise ValueError("Document ID cannot be empty")

            from faultmaven.modules.knowledge.infrastructure.persistence.knowledge_item_repository import (  # noqa: E501
                DatabaseKnowledgeItemRepository,
            )
            from faultmaven.utils.runbook_id import is_builtin_item_id

            try:
                builtin = is_builtin_item_id(document_id)
                discarded: List[str] = []

                # Step 0: an authored document's traces, before the row change.
                if not builtin:
                    await self._erase_conversion_traces(document_id, purge)

                async with self._db_session_factory() as session:
                    repo = DatabaseKnowledgeItemRepository(session)
                    item = await repo.get_by_id(document_id)
                    if item is None:
                        return {
                            "success": False,
                            "error": f"Document {document_id} not found",
                        }

                    # Step 1: the row change.
                    if builtin:
                        removed = await repo.update_fields(
                            document_id, {"is_published": False}, commit=False
                        )
                        action = "unpublished"
                    else:
                        # Before the DELETE, the row locked: the drafts' key
                        # to the item is ON DELETE SET NULL, so after it none
                        # names the item.
                        discarded = await discard_drafts_naming_item(
                            session, document_id
                        )
                        removed = await repo.delete(document_id, commit=False)
                        action = "deleted"

                    if not removed:
                        # Zero rows matched. NEVER touch the shared vector store
                        # when this session did not change the row: an
                        # unguarded vector delete here would let any tenant
                        # destroy platform content for everyone (#770).
                        await repo.rollback()
                        return {
                            "success": False,
                            "error": f"Document {document_id} not {action}",
                        }

                    # Step 2: commit. From here no door admits the document.
                    await repo.commit()

                # Step 3: an authored document's vectors, best effort.
                store = self._vector_store
                if action == "deleted" and store:
                    try:
                        count = await store.delete_documents_by_parent_id(document_id)
                    except asyncio.CancelledError:
                        logger.warning(
                            "Deleted document %s; removing its vectors was "
                            "cancelled. No KB door serves them; only the "
                            "authored-orphan sweep, once armed, removes them.",
                            document_id,
                        )
                        raise
                    except Exception as vector_error:
                        logger.warning(
                            "Deleted document %s; removing its vectors failed "
                            "(%s). No KB door serves them; only the "
                            "authored-orphan sweep, once armed, removes them.",
                            document_id,
                            exception_class_name(vector_error),
                        )
                    else:
                        logger.info(
                            f"Removed {count} chunks for document {document_id}"
                        )

                # Step 4: team shares, after the commit, best effort.
                if action == "deleted" and self._share_repo:
                    try:
                        await self._share_repo.delete_for_resource(
                            "knowledge_item", document_id
                        )
                    except Exception as share_error:
                        logger.error(
                            "Deleted document %s, but removing its team share "
                            "rows failed (%s). They grant nothing — visibility "
                            "is computed from knowledge_items rows — but remain "
                            "in resource_shares until removed by hand.",
                            document_id,
                            exception_log_name(share_error),
                        )

                logger.info(f"{action} document {document_id}")
                if discarded:
                    logger.info(f"Discarded drafts {discarded} of {document_id}")
                return {
                    "success": True,
                    "document_id": document_id,
                    "action": action,
                }

            except ValidationException:
                raise
            except Exception as e:
                logger.error(
                    f"Failed to remove document {document_id}: {exception_log_name(e)}"
                )
                raise RuntimeError(f"Document removal failed: {str(e)}") from e

    async def _erase_conversion_traces(
        self, document_id: str, purge: TracePurge
    ) -> None:
        """Purge the LLM traces of each conversion that made model calls and
        has a draft naming the document (#2575, ``trace_purge``); raise when
        one cannot be purged. The session closes before the first erase, so no
        transaction is open across the trace backend's calls.
        """
        if purge.eraser is None:
            return
        async with self._db_session_factory() as session:
            owners = await conversions_naming_item(session, document_id)
        await purge.erase(owners)

    async def get_document_statistics(self) -> Dict[str, Any]:
        """Get knowledge base statistics from SQLite."""
        with self._tracer.trace("knowledge_service_get_statistics"):
            try:
                documents_by_type: Dict[str, int] = {}
                tag_counts: Dict[str, int] = {}
                total_documents = 0

                from sqlalchemy import func as sa_func
                from sqlalchemy.future import select

                from faultmaven.infrastructure.persistence.models import (
                    ConversionDraftModel,
                )

                async with self._db_session_factory() as session:
                    # Count by document_type
                    result = await session.execute(
                        select(
                            ConversionDraftModel.document_type,
                            sa_func.count(),
                        )
                        .where(ConversionDraftModel.status == "verified")
                        .group_by(ConversionDraftModel.document_type)
                    )
                    for dtype, count in result.all():
                        documents_by_type[dtype or "runbook"] = count
                        total_documents += count

                    # Tags from verified drafts
                    tag_result = await session.execute(
                        select(ConversionDraftModel.tags).where(
                            ConversionDraftModel.status == "verified",
                            ConversionDraftModel.tags.isnot(None),
                        )
                    )
                    for (raw_tags,) in tag_result.all():
                        if isinstance(raw_tags, str):
                            for t in raw_tags.split(","):
                                t = t.strip()
                                if t:
                                    tag_counts[t] = tag_counts.get(t, 0) + 1

                most_used_tags = sorted(
                    tag_counts.keys(), key=lambda t: tag_counts[t], reverse=True
                )[:10]

                return {
                    "total_documents": total_documents,
                    "documents_by_type": documents_by_type,
                    "most_used_tags": most_used_tags,
                    "last_updated": to_json_compatible(datetime.now(timezone.utc)),
                    "vector_store_enabled": self._vector_store is not None,
                }
            except Exception as e:
                logger.error(f"Failed to get statistics: {exception_log_name(e)}")
                raise

    @staticmethod
    def _extract_frontmatter_for_rag(content: str) -> Dict[str, str]:
        """Extract RAG-relevant metadata from YAML frontmatter."""
        from faultmaven.utils.frontmatter import extract_frontmatter_metadata

        return extract_frontmatter_metadata(content)

    @staticmethod
    def _build_index_model(item) -> KnowledgeBaseDocument:
        """Snapshot a ``knowledge_items`` row as the document to index.

        Reads every field eagerly into a new object, so the result keeps
        describing the row as it was at this instant even after the row is
        mutated in place. ``update_document_metadata`` depends on that: it
        takes one of these before applying the update and one after, and the
        first is the only in-process record of what the current vectors mean
        once the snapshot has been mutated.
        """
        return KnowledgeBaseDocument(
            document_id=item.item_id,
            title=item.title,
            content=item.content,
            document_type=item.item_type.value,
            tags=list(item.tags) if item.tags else [],
            source_url=item.source_url,
            scope=item.scope.value,
            owner_id=item.owner_id,
            created_at=item.created_at.isoformat() if item.created_at else "",
            updated_at=item.updated_at.isoformat() if item.updated_at else "",
        )

    @staticmethod
    def _chunks(content: str) -> List[str]:
        """``content`` as the KB indexer chunks it."""
        from faultmaven.modules.knowledge.domain.services.content_chunker import (
            ContentChunker,
        )

        return ContentChunker().split(content)

    @staticmethod
    async def _index_ticket(
        chunks: List[str],
        *,
        principal: str,
        window_seconds: Optional[float] = None,
        forced: bool = False,
    ) -> "IndexTicket":
        """The KB indexing slot's ticket for ``chunks`` (#2055), taken before
        anything is written and held through its embed.

        ``window_seconds`` is what this request may still spend, None meaning
        ``INDEX_REQUEST_WINDOW_SECONDS``; a document alone must fit the setting.
        Tokens are counted only when the setting is non-zero, in a worker under
        ``principal``'s slot (#2851), and the count's time, its wait for a slot
        included, is spent from the window: at 0 nothing is refused, and the
        guard counts inside the embed. ``forced`` (the boot repair) is never
        refused. The ticket holds the priced count, the 413 prints the plain.

        Raises:
            IndexAdmissionRefused: 413 or 503, see ``IndexAdmission.admit``.
            EmbedderUnavailable: a window is set and the tokens could not be
                counted: ``queued_too_long`` when no count slot freed within
                its wait, else ``worker_failed``.
        """
        from faultmaven.config.settings import get_settings
        from faultmaven.infrastructure.embedding_guard import count_index_tokens
        from faultmaven.infrastructure.index_slot import index_admission, now

        limit = float(get_settings().knowledge.index_request_window_seconds)
        window = limit if window_seconds is None else window_seconds
        started = now()
        counted = None
        if limit > 0:
            try:
                counted = await count_index_tokens(chunks, principal=principal)
            except EmbedderUnavailable:  # no count slot freed within its wait
                if window > 0 and not forced:
                    raise  # else refused nothing, as a count with no answer
        plain, tokens = counted or (None, None)
        if forced:
            return index_admission.admit_forced(chunks, tokens, principal=principal)
        if window > 0:  # a window the count spent is busy, never "no window"
            window = max(window - (now() - started), 0.001)
        return index_admission.admit(
            chunks,
            tokens,
            principal=principal,
            window_seconds=window,
            size_limit_seconds=limit,
            plain_tokens=plain,
        )

    async def _index_document_in_vector_store(
        self,
        document: KnowledgeBaseDocument,
        prechunked: Optional[List[tuple[str, List[float]]]] = None,
        *,
        enterprise_id: str,
        generation: str,
        ticket: "Optional[IndexTicket]" = None,
    ) -> int:
        """Index a document's chunks + embeddings into the vector store, under
        ``generation``, deleting nothing (#2388).

        Each chunk's id is ``{document_id}_chunk_{i}_{generation}``, and its
        metadata carries ``vector_generation`` and ``indexed_at`` (epoch
        seconds). A chunk is served only while its row carries ``generation``,
        so a writer never removes a peer's chunks to replace its own. The
        writer that then switches a row's generation deletes the one it
        replaced once its commit has landed (:meth:`_delete_replaced_generation`);
        the collectors (the generation sweep, the reconcile) take what that
        leaves. A re-run under the same generation is idempotent:
        ChromaDB's ``add`` keeps the chunk already stored under an id and adds
        the rest (measured on chromadb 1.5.8).

        Args:
            generation: REQUIRED — the ``vector_generation`` of the row these
                chunks are for: the one the pack row is about to be inserted
                with, the authored row was inserted with, the update is about to
                write, or the repaired row holds.
            enterprise_id: REQUIRED — the ``enterprise_id`` of the persisted
                ``knowledge_items`` row this document is, stamped onto every
                chunk (#1168). Always the ROW's own value, never the ambient
                request tenant: a global-tier row carries the platform
                (Standalone) enterprise, and a repair or re-index may run with
                no request bound at all. ``KnowledgeBaseDocument`` has no such
                field (it is an API model), which is why it travels here.
            prechunked: Build-time ``(chunk_text, embedding)`` pairs from a KB
                pack. When supplied, the document is NOT re-chunked or
                re-embedded — these exact chunk texts and vectors are written.
                This is the fast, model-free boot path for shipped runbooks
                (embedding 1244 chunks on a CPU-limited pod otherwise takes
                ~tens of minutes). When None, the document is chunked with
                :class:`ContentChunker` and embedded with BGE-M3 — the
                upload/draft path. Per-chunk metadata is derived from the
                document frontmatter either way (it is not carried in the pack).
            ticket: The KB indexing slot's ticket (:meth:`_index_ticket`,
                #2055): its chunks are the ones embedded, in its worker. None
                chunks here and embeds with no KB ticket, in a worker from
                the evidence slot; every production caller passes one.
        Returns:
            Number of chunks indexed. Never 0 for a failure — see Raises.

        Raises:
            KnowledgeBaseError: If the embedding model is unavailable or times
                out, or the content yields no chunks. This used to ``return 0``, and half
                the callers checked that sentinel while half ignored it — so
                on the live update path the old vectors were already deleted,
                nothing replaced them, and the API answered 200. The document
                became permanently unsearchable while its SQL row looked
                healthy to every later consistency check (#945). A raise makes
                every caller fail closed by default; tolerating it is now
                opt-IN and visible at the call site.
                Also raised when ``document`` names no knowledge tier
                (``KNOWLEDGE_SCOPE_REQUIRED``) or names one that does not exist
                (``KNOWLEDGE_SCOPE_INVALID``) — see :func:`require_write_scope`.
            ValueError: If ``enterprise_id`` is not a non-blank string (#1168)
                — refused first, before any store check, chunking or
                embedding, with the same rule and message as the store's own
                refusal (:meth:`VectorMetadata.require_enterprise_id_value`) —
                or ``generation`` is not a non-empty string.
        """
        # The live KB writer's tier check (#1166). ``KnowledgeBaseDocument.scope``
        # is required, which stops an omission at construction; this is the belt
        # to that brace, for anything reaching the indexer without having gone
        # through the model — a duck-typed stand-in, a future DTO. Ahead of the
        # ``_vector_store`` check on purpose: whether a store happens to be
        # configured says nothing about whether the caller made a tier decision,
        # and a refusal that only fires in some deployments is not a guard.
        #
        # The document's ``scope`` is read exactly ONCE, here, and the stamp
        # below is derived from the value this returns. Re-reading
        # ``document.scope`` at stamping time would be a second evaluation —
        # and for the property-backed stand-ins this guard exists to catch, the
        # second one is the unchecked one.
        _scope = require_write_scope(
            getattr(document, "document_id", None), getattr(document, "scope", None)
        )

        # The tenant check (#1168), for the same reasons and in the same place:
        # ahead of the ``_vector_store`` early exit, because a refusal that only
        # fires in deployments with a store is not a guard; before any chunking
        # or embedding, because a call that cannot be written must not pay for
        # a cold model load first; and OUTSIDE the ``try`` below, because a
        # missing tenant is the caller's programming error, not the transient
        # ``KNOWLEDGE_INDEXING_FAILED`` that handler reports. The RAW argument
        # is checked, and this check is what refuses a non-string or blank
        # tenant: ``VectorMetadata`` alone decodes bytes (``b"ent"`` becomes
        # ``"ent"``) and admits whitespace. The store re-checks each chunk's
        # metadata as a second layer.
        VectorMetadata.require_enterprise_id_value(
            enterprise_id, document_id=getattr(document, "document_id", None)
        )
        if not (isinstance(generation, str) and generation):
            raise ValueError(
                f"KB write for document {getattr(document, 'document_id', None)!r} "
                f"names no vector_generation (got {generation!r}) (#2388)"
            )

        if not self._vector_store:
            return 0

        try:
            if prechunked is not None:
                # Pack fast path: write the pack's chunk texts + vectors as-is.
                # No ContentChunker, no model load.
                chunks = [text for text, _ in prechunked]
                embeddings = [embedding for _, embedding in prechunked]
                if not chunks:
                    raise KnowledgeBaseError(
                        f"Pack supplied 0 chunks for {document.document_id}",
                        error_code="KNOWLEDGE_NO_CHUNKS",
                    )
            else:
                from faultmaven.infrastructure.embedding_guard import (
                    embed_texts_or_raise,
                )
                from faultmaven.modules.knowledge.domain.services.content_chunker import (  # noqa: E501
                    ContentChunker,
                )

                chunks = (
                    ticket.chunks
                    if ticket is not None
                    else ContentChunker().split(document.content)
                )
                if not chunks:
                    raise KnowledgeBaseError(
                        f"No chunks produced for document {document.document_id}",
                        error_code="KNOWLEDGE_NO_CHUNKS",
                    )
                # Batch-embed all chunks off the event loop, through the one
                # module that owns "the embedder would not load OR would not
                # return". This used to hand-roll the None check with no time
                # bound at all, so an unavailable model raised but a hung one
                # held the request open indefinitely (#953).
                embeddings = await embed_texts_or_raise(
                    chunks,
                    subject=f"Indexing document {document.document_id}",
                    operation="index_document",
                    ticket=ticket,
                )

            # Extract RAG-enrichment fields from frontmatter
            fm_meta = self._extract_frontmatter_for_rag(document.content)

            # Derived from the tier validated at the top of this method — not
            # from a second read of ``document.scope`` (#1166). This line used
            # to be ``getattr(document, "scope", "global") or "global"``, which
            # reached the platform tier three separate ways: pass it, omit it,
            # or pass a falsy value.
            _meta_scope = metadata_scope_floor(_scope)
            indexed_at = int(time.time())

            # Build per-chunk document dicts
            doc_dicts = []
            for i, chunk in enumerate(chunks):
                meta = VectorMetadata(
                    title=document.title,
                    document_type=document.document_type,
                    tags=document.tags or [],
                    source_url=document.source_url,
                    scope=_meta_scope,
                    owner_id=getattr(document, "owner_id", None),
                    enterprise_id=enterprise_id,
                    created_at=document.created_at,
                    updated_at=document.updated_at,
                    domain=fm_meta.get("domain"),
                    service=fm_meta.get("service"),
                    last_updated=fm_meta.get("last_updated"),
                    status=fm_meta.get("status"),
                    severity=fm_meta.get("severity"),
                    symptom_class=fm_meta.get("symptom_class"),
                    chunk_index=i,
                    total_chunks=len(chunks),
                    parent_document_id=document.document_id,
                    vector_generation=generation,
                    indexed_at=indexed_at,
                )
                doc_dicts.append(
                    {
                        "id": chunk_id(document.document_id, i, generation),
                        "content": chunk,
                        "metadata": meta.to_chroma_metadata(),
                    }
                )

            # add_documents re-runs this refusal; here it fires before the
            # store is called. Unreachable for dicts built by
            # to_chroma_metadata() (it emits only declared keys).
            for d in doc_dicts:
                VectorMetadata.reject_undeclared_keys(d["metadata"])

            await self._vector_store.add_documents(doc_dicts, embeddings=embeddings)

            logger.info(
                "Indexed document into vector store",
                extra={
                    "document_id": document.document_id,
                    "title_len": len(document.title or ""),
                    "chunk_count": len(chunks),
                },
            )
            return len(chunks)

        except KnowledgeBaseError:
            # Must survive the blanket handler below, which would otherwise
            # catch it and restore the exact 0-sentinel this change removes —
            # a typed raise a handler swallows one frame later is not a fix.
            raise
        except Exception as e:
            logger.error(
                f"Failed to index document in vector store: {exception_log_name(e)}"
            )
            raise KnowledgeBaseError(
                f"Vector indexing failed for {document.document_id}: {e}",
                error_code="KNOWLEDGE_INDEXING_FAILED",
            ) from e

    async def ingest_runbook(
        self,
        document_id: str,
        title: str,
        content: str,
        enterprise_id: str,
        scope: str,
        document_type: str = "runbook",
        tags: Optional[List[str]] = None,
        source_url: Optional[str] = None,
        owner_id: Optional[str] = None,
        team_id: Optional[str] = None,
        verified_by: Optional[str] = None,
        verification_level: "Optional[VerificationLevel]" = None,
        prechunked: Optional[List[tuple[str, List[float]]]] = None,
        pack_content_hash: Optional[str] = None,
        pack_digest: Optional[str] = None,
        shipped: bool = False,
        replaces_generation: Optional[str] = None,
        replaces_updated_at: Optional[datetime] = None,
        record: "Optional[Callable[[AsyncSession], Awaitable[bool]]]" = None,
        index_window_seconds: Optional[float] = None,
        security: Optional[SecurityAnswer] = None,
    ) -> int:
        """Promote runbook content to a fully-published KnowledgeItem.

        The row is inserted under a new ``vector_generation`` (#2388), and the
        vectors are written under it. The one vector delete is a pack
        replacement's, of the generation it replaced, once its commit is known
        to have landed (:meth:`_delete_replaced_generation`, ruling (i)).

        * **Authored** (``shipped`` false): the row first, ``ingest_complete``
          false, then the vectors, then :meth:`_complete_authored_ingest`: one
          transaction that completes the row, writes its team share and runs
          the caller's ``record`` (#2394, #2396). The runbook is ready only in
          the commit that records its caller's success.
        * **Pack** (``shipped`` true): the vectors first, then
          :meth:`_insert_pack_row`, one transaction that deletes the row it
          replaces (guarded on ``replaces_generation``, ``replaces_updated_at``),
          INSERTs this one complete, deletes the id's shares that are not the
          pack's own, ensures a team scope's own share (an idempotent add), and
          commits (#2386). The ``kb_seed`` maintenance role holds INSERT and
          DELETE on ``knowledge_items`` and no UPDATE, and only SELECT on
          ``resource_shares``, so a global pack row's transaction reads the
          id's shares and writes none: the shipped (all-global) pack issues no
          share write.

        **The failure contract (#2397, #2063, #2388).** The two stores cannot
        commit together, and no KB door needs them to: every door admits a
        chunk only when its parent's row is complete and published at query
        time and carries the chunk's generation (:meth:`admitted_generations`).
        So a failure deletes no vector. What it leaves:

        * Vectors no row admits: whatever the indexer wrote, all, part, or an
          ``add_documents`` that lands after the cancel (on the HTTP ChromaDB
          client it runs on ``CHROMA_EXECUTOR``, and a cancellation ends the
          await, not the thread, #2397). Their generation is no row's. A
          built-in id's are collected by the generation sweep, or by
          ``kb_init._reconcile_vectors`` when no row stands, once older than
          ``KB_INCOMPLETE_INGEST_MAX_AGE_HOURS``. An authored id's are
          collected only by the authored-orphan sweep, which is report-only
          unless an operator arms it; until then they are inert, since a retry
          mints a fresh ``authored_item_id()``. Under
          ``TENANT_PROVIDER=multi`` nothing collects by default: the web
          lifespan skips ``bootstrap_kb``, and ``kb_seed``'s sweeps are
          report-only.
        * **Pack.** A failed transaction leaves the row it would have replaced
          as it was: a peer that replaced the row first with another version
          makes the guarded DELETE match nothing and the INSERT conflict (with
          this version, nothing is written: #2244), and the conflict rolls
          the DELETE back (under SQLite the loser may get ``SQLITE_BUSY``
          instead). The caller records the failure and the next bootstrap
          decides again. A COMMIT in doubt that landed leaves this call's row
          with this call's chunks, served. Two live replicas on different pack
          versions therefore alternate the row at each other's boots: only the
          surviving row's generation is served, and each alternation's winner
          deletes the generation it replaced; the loser's chunks are left for
          the sweep.
        * **Authored.** An exception or a cancellation from ``create`` on runs
          one SQL-only cleanup, :meth:`_delete_knowledge_item_row`: it deletes
          the row carrying this call's ``created_at`` only while that row is
          still incomplete, so it never deletes a completed row (#2365, #2378,
          #2396). No share needs deleting: one is written only in the
          transaction that completes its row. Then:

          - A failure before the completing COMMIT is issued (the INSERT, the
            vectors, the flip, the share, ``record``, or a session that never
            opened) made nothing ready, and is re-raised as itself, whatever
            the cleanup found. A row the cleanup could not remove never completed
            and stays incomplete: never served or listed, refused by
            :meth:`reindex_missing_vectors`, and deleted with its vectors by
            ``sweep_incomplete_ingests`` once its ``created_at`` is older than
            ``KB_INCOMPLETE_INGEST_MAX_AGE_HOURS`` (armed on the web startup;
            under ``kb_seed`` only when ``resolve_incomplete_sweep_mode``
            answers ``armed``).
          - A failure from that COMMIT on (the COMMIT, or its session's exit
            after it) is decided by the cleanup's delete, which waits for the
            transaction's lock. It matched the row: the COMMIT did not land,
            and the error is re-raised. It matched nothing and the row under
            this stamp is complete: the COMMIT landed with the caller's
            record, and an exception becomes this call's success. It matched
            nothing and no such row stands: the error. It raised:
            :class:`IngestOutcomeUnknown`, the row then complete with the
            caller's record, or incomplete and left for the sweep where it is
            armed.
          - A cancellation is always re-raised as it arrived, whatever the
            delete found: the state is consistent either way. While the task
            is being cancelled (``cancelling() > 0``), a failure carrying a
            ``CancelledError`` on its ``__cause__`` or ``__context__`` chain
            is one too, so it is never answered as a success or as
            :class:`IngestOutcomeUnknown`. A ``TimeoutError`` from
            ``asyncio.timeout()`` chains one with no cancellation pending, and
            is an exception.

          An INSERT whose COMMIT is in doubt can stand too: a COMMIT the server
          received can complete after ``create`` raised (on PostgreSQL a
          cancelled or timed-out command aborts its transport and sends no
          CancelRequest, ``pg_connection``), and the guarded delete then
          matches nothing. That row is incomplete, for the sweep. Another
          call's row under the id never carries this call's stamp, so it stays.
          Chunks this call wrote are never admitted with another call's row:
          their generation is this call's.

        Args:
            document_id: Stable id used for both the relational row and the
                ChromaDB document.
            enterprise_id: The enterprise the row is isolated to (ADR-017 D1).
                Required for every tier including global: it is what RLS keys
                on, and the global-write policy compares it against the
                Standalone sentinel.
            scope: REQUIRED knowledge tier — ``global`` | ``team`` |
                ``personal``. No default (#1166): ``global`` is the platform
                corpus every tenant reads, so publishing into it must be a
                decision the call site states, not one it inherits by staying
                quiet. Global authoring is gated separately (route-layer
                ``require_global_authoring_allowed`` /
                ``ensure_global_authoring_allowed``); this parameter is about
                the tier being *named*, not about who may name it.
            pack_content_hash: The KB pack's ``content_hash`` for this
                runbook, when the pack bootstrap is the caller. Stamped on the
                row as ``metadata.pack_content_hash`` — what the next boot's
                skip compares the pack against, so a later edit of the row is
                never mistaken for a new pack version (#1966). Every other
                caller leaves it out and the metadata stays ``{}``.
            pack_digest: Stamped with it, as ``metadata.pack_digest`` (#2244).
            replaces_updated_at: See :meth:`_insert_pack_row`; 0 when that
                writes nothing.
            verified_by: A REAL user_id (from verify_draft) or None. Never a
                sentinel string — it is an FK to users.user_id. When None and
                no explicit verification_level is given, the item is
                EXPERIMENTAL. Trust for non-user-verified content (e.g.
                platform-shipped runbooks) goes through verification_level,
                not a fake verified_by.
            verification_level: Explicit trust level. When provided it wins
                over the verified_by-derived default — lets platform runbooks
                ship as COMMUNITY without a verified_by FK value. When None,
                falls back to the legacy derive so upload callers are
                unchanged.
            security: The security check's answer for this exact ``content``,
                given earlier in the same request (#2661): enforced here, where
                the check would run, instead of running it again. An answer for
                any other text is ignored and the check runs.
            prechunked: Optional build-time ``(chunk_text, embedding)`` pairs
                from a KB pack. When provided, the runbook is written without
                chunking or loading BGE-M3 — the fast boot path for shipped
                runbooks. See :meth:`_index_document_in_vector_store`.
            shipped: True ONLY for platform-shipped KB pack content
                (``bootstrap/kb_init.py``). The title of every other runbook
                is user- or model-supplied text, shown to every reader of its
                tier and never reversed, so it is redacted here, once, before
                the row or the vectors carry it (#1981) — the rule
                :meth:`update_document` already applies. Its BODY is never
                rewritten: a body holding a credential is refused
                (:func:`enforce_runbook_security`, #2012), here, before
                anything is written. A shipped title and body are vendored,
                reviewed source: stored as written, neither scrubbed nor
                security-checked (only bounded, as every text is), so that a
                redaction outage that begins after a healthy start (Presidio
                going down mid-seed under a fail-closed posture) cannot stop
                the platform corpus from seeding, and the pack's own titles
                are never rewritten. A seed that STARTS with the analyzer down
                runs regex-only and does not raise either way. Defaults to
                False: a caller that says nothing gets the scrub and the check.
            replaces_generation: ``shipped`` only: the generation of the row
                under ``document_id`` the caller observed, which the pack
                transaction deletes, guarded on it. None when it observed no
                row.
            record: The caller's own write, run in the completing transaction
                after the flip and the share (#2396). Required for an authored
                ingest, refused for ``shipped``. True records the caller's
                success and the transaction commits; False, or a raise, rolls
                the completion back with it. It must not commit.
            index_window_seconds: An authored ingest's indexing window: what
                the request may still spend on it (#2055). None means
                ``INDEX_REQUEST_WINDOW_SECONDS``.

        Returns:
            Number of chunks indexed in ChromaDB (always > 0 on success): a
            successful return means both stores are populated and the row is
            complete. On failure the method raises, and what is left is the
            failure contract above: nothing a KB door serves, but for the
            residuals it names.

        Raises:
            ValidationException: ``content`` is longer than
                ``DRAFT_CONTENT_MAX_CHARS`` (422, #3155), from any caller,
                shipped included. Checked first; nothing has been written.
            RunbookQualityError: a non-shipped body holds a secret or a
                destructive command (422). Nothing has been written.
            IndexAdmissionRefused: an authored ingest that would not fit the
                indexing window (413, or 503 behind other indexing; #2055).
                Nothing has been written. So is an ``EmbedderUnavailable``
                raised when a window is set and the tokens could not be
                counted.
            IngestNotRecorded: ``record`` returned False. Nothing was
                published.
            IngestOutcomeUnknown: the completing COMMIT raised, and whether
                it landed could not be learned.
            ValueError: ``replaces_generation`` without ``shipped``; ``record``
                missing for an authored ingest, or given for ``shipped``.
        """
        # Every write of KB document text holds the draft bound (#3155).
        ensure_draft_content_within_bound(content)
        # Lazy imports keep this method self-contained against the knowledge
        # vertical (avoids top-level cycles between service and persistence).
        from faultmaven.modules.knowledge.domain.models.knowledge_item import (
            PACK_CONTENT_HASH_KEY,
            PACK_DIGEST_KEY,
            KnowledgeItem,
            KnowledgeItemType,
            VerificationLevel,
        )
        from faultmaven.modules.knowledge.infrastructure.persistence.knowledge_item_repository import (
            DatabaseKnowledgeItemRepository,
        )
        from faultmaven.modules.knowledge.taxonomy import KnowledgeScope

        if replaces_generation is not None and not shipped:
            raise ValueError("replaces_generation is the pack path's alone")
        if shipped == (record is not None):
            raise ValueError(
                "record is required for an authored ingest, and only there"
            )
        now = datetime.now(timezone.utc)

        if not shipped:
            from faultmaven.infrastructure.persistence.models import (
                KnowledgeItemModel,
            )

            # The body, before any row or vector carries it (#2012): one
            # holding a credential is refused, never rewritten. Every
            # non-shipped publish converges here — upload, and ``verify_draft``
            # for a template, conversion or case draft, including a draft
            # whose ``validation_passed`` predates the secret check. The owner
            # is the user who asked, the check's principal; an ingest with no
            # owner checks as the system (#2661). A check this request already
            # ran on this exact text is enforced, not run again.
            if security is not None and security.content == content:
                security.enforce()
            else:
                await aenforce_runbook_security(
                    content, principal=owner_id or SYSTEM_GATE_PRINCIPAL
                )

            # The title, before any row or vector carries it (#1981). A title
            # that cannot be scrubbed (``RedactionUnavailableError`` under a
            # fail-closed posture) is not written, and nothing has been written
            # yet.
            title = await sanitize_item_title(
                self._sanitizer, title, KnowledgeItemModel.title
            )

        # Normalize tags to strings up front so BOTH the relational
        # KnowledgeItem and the Pydantic KnowledgeBaseDocument below receive
        # str tags. YAML frontmatter can yield numeric tags (e.g. a bare
        # ``503`` in ``tags: [istio, 503, envoy]``). KnowledgeItem coerces in
        # __post_init__, but KnowledgeBaseDocument is a Pydantic model with a
        # ``List[str]`` field and no such hook — it rejected the int and
        # failed the whole runbook ingest. Coercing once here covers both.
        if tags:
            tags = [str(tag) for tag in tags]

        item = KnowledgeItem(
            item_id=document_id,
            # Isolation is not optional for any tier (ADR-017 D1): every row
            # carries an enterprise, GLOBAL included, and the column is NOT
            # NULL. What GLOBAL drops is the ORGANIZATION — it is the
            # organization-free platform tier (#770), which is what
            # ``knowledge_items_global_org_check`` states.
            enterprise_id=enterprise_id,
            # Billing attribution, read from the actor's organization like every
            # other writer (ADR-017 D2). It used to be a parameter, and not one
            # of the three call sites ever supplied it — so every runbook this
            # path published was billed to nobody, silently, and the parameter
            # read as a decision somebody had made. Forced to None for GLOBAL:
            # the platform tier is organization-free (#770,
            # ``knowledge_items_global_org_check``).
            organization_id=(
                None
                if KnowledgeScope(scope) == KnowledgeScope.GLOBAL
                else get_current_billing_organization_id()
            ),
            title=title,
            content=content,
            item_type=KnowledgeItemType.RUNBOOK,
            scope=KnowledgeScope(scope),
            owner_id=owner_id,
            tags=list(tags) if tags else [],
            source_url=source_url,
            # Explicit verification_level wins; otherwise derive from
            # verified_by (COMMUNITY when a real user verified, else
            # EXPERIMENTAL). The explicit override exists so platform-
            # shipped runbooks can carry COMMUNITY trust WITHOUT a fake
            # verified_by FK value — verified_by is a real user_id or
            # NULL, never a sentinel.
            verification_level=(
                verification_level
                if verification_level is not None
                else (
                    VerificationLevel.COMMUNITY
                    if verified_by
                    else VerificationLevel.EXPERIMENTAL
                )
            ),
            verified_by=verified_by,
            verified_at=now if verified_by else None,
            created_at=now,
            updated_at=now,
            # An authored row is not complete until its vectors are written:
            # never listed or re-embedded meanwhile (#2394). A pack row is
            # complete from its INSERT, since the ``kb_seed`` maintenance role
            # may not UPDATE the table.
            ingest_complete=shipped,
            metadata=(
                {PACK_CONTENT_HASH_KEY: pack_content_hash, PACK_DIGEST_KEY: pack_digest}
                if pack_content_hash
                else {}
            ),
        )
        # Team publish: record visibility in the share table (source of truth,
        # ADR-013 §D4). The scope enum stays 'team' ⟺ ≥1 share row.
        # Cross-ENTERPRISE shares are impossible by construction — the share
        # carries the item's own enterprise_id, and a team belongs to exactly
        # one enterprise. Cross-organization shares inside it are the point.
        share_team = team_id if scope == KnowledgeScope.TEAM.value else None
        doc_model = KnowledgeBaseDocument(
            document_id=document_id,
            title=title,
            content=content,
            document_type=document_type,
            tags=tags or [],
            source_url=source_url,
            scope=scope,
            owner_id=owner_id,
            created_at=to_json_compatible(now),
            updated_at=to_json_compatible(now),
        )

        async def index(ticket: "Optional[IndexTicket]" = None) -> int:
            # The row's NOT NULL enterprise_id, and the generation it carries.
            chunks = await self._index_document_in_vector_store(
                doc_model,
                prechunked=prechunked,
                enterprise_id=enterprise_id,
                generation=item.vector_generation,
                ticket=ticket,
            )
            if chunks <= 0:
                raise RuntimeError(
                    f"Vector indexing produced 0 chunks for {document_id}. "
                    f"Common causes: BGE-M3 model unavailable, ChromaDB "
                    f"unreachable, or chunker produced no output."
                )
            return chunks

        if shipped:
            # Vectors first: before the transaction they are no row's, and a
            # 0-chunk write raises before any row exists.
            chunks_created = await index()
            written = await self._insert_pack_row(
                item,
                replaces_generation=replaces_generation,
                team_id=share_team,
                created_by=owner_id or verified_by,
                replaces_updated_at=replaces_updated_at,
            )
            return chunks_created if written else 0

        # The indexing slot's ticket, before the row (#2055): a refusal leaves
        # nothing written, and the ticket is held through the embed.
        ticket = await self._index_ticket(
            self._chunks(content),
            principal=owner_id or SYSTEM_GATE_PRINCIPAL,
            window_seconds=index_window_seconds,
        )

        # A failure or a cancellation from the row's INSERT on runs one SQL
        # cleanup (#2365): ``create`` commits before it refreshes, so a failure
        # or cancel can land after the row has (#2378). It removes the row
        # stamped ``now`` only while it is incomplete, so it leaves what a live
        # peer holds and a row this call completed (#2396). It never touches
        # the vectors: without the row, none is admitted (#2397). A failure
        # from the completing COMMIT on is decided by what the cleanup found;
        # the docstring states what is left.
        commit_state = _CommitState()
        try:
            async with self._db_session_factory() as session:
                await DatabaseKnowledgeItemRepository(session).create(item)
            chunks_created = await index(ticket)
            await self._complete_authored_ingest(
                document_id,
                created_at=now,
                team_id=share_team,
                enterprise_id=enterprise_id,
                created_by=owner_id or verified_by,
                record=record,
                commit_state=commit_state,
            )
        except (Exception, asyncio.CancelledError) as failure:
            cleanup = await self._delete_knowledge_item_row(document_id, created_at=now)
            if commit_state.issued:
                cancelled = _arrived_cancelled(failure)
                if cleanup == _COMPLETED:
                    logger.warning(
                        "Completing knowledge item %s raised (%s), and its commit "
                        "landed with its caller's record: %s",
                        document_id,
                        exception_class_name(failure),
                        (
                            "the cancellation is re-raised"
                            if cancelled
                            else "it succeeded"
                        ),
                    )
                    if not cancelled:
                        return chunks_created
                elif cleanup is None and not cancelled:
                    raise IngestOutcomeUnknown(document_id) from failure
            raise
        finally:
            # Released here only if no encode was submitted; a submitted one
            # releases it when its thread settles.
            ticket.close()

        return chunks_created

    async def _insert_pack_row(
        self,
        item: Any,
        *,
        replaces_generation: Optional[str],
        team_id: Optional[str],
        created_by: Optional[str],
        replaces_updated_at: Optional[datetime] = None,
    ) -> bool:
        """A pack row's one transaction (#2388): DELETE the row it replaces,
        guarded on ``replaces_generation``; INSERT ``item``; delete the id's
        shares other than the pack's own (#2386); ensure the pack's own team
        share (an idempotent add); COMMIT.

        **The share rule (#2386).** The pack's own share is the team share to
        ``team_id`` (passed only at team scope), and it is written only when
        ``team_id`` is set and a share repository is wired; a team-scoped
        entry without either ends with a team row and no share. Every other
        share of the id is removed, whatever the scope, so a team the runbook
        moved away from loses it. The id's shares are read first, and a DELETE
        is issued only for one that is not the pack's own: a re-ingest at the
        same team keeps its share, and a global row with none writes nothing.
        The ``kb_seed`` maintenance role holds only SELECT on
        ``resource_shares``: should a stale share stand on an id it seeds, the
        DELETE is refused, the transaction rolls back and the runbook is
        reported failed, as a team pack row already is under that role. No
        share can stand there today: that role cannot write one, and shares
        are written only at ingest.

        The INSERT is issued before any share statement, so a duplicate id
        raises there and rolls the whole transaction back, the guarded DELETE
        included. ``PostgreSQLShareRepository``, bound to this session, never
        commits; ``repo.commit()`` commits the transaction. Anything that
        raises leaves the transaction uncommitted, and closing the session
        rolls it back.

        Once the transaction is known to have committed with its guarded
        DELETE matched, the replaced generation's chunks are never served
        again, and :meth:`_delete_replaced_generation` deletes them, best
        effort (ruling (i) on #2388).
        """
        from faultmaven.infrastructure.persistence.share_repository import (
            PostgreSQLShareRepository,
        )
        from faultmaven.modules.knowledge.infrastructure.persistence.knowledge_item_repository import (  # noqa: E501
            DatabaseKnowledgeItemRepository,
        )

        replaced = False
        async with self._db_session_factory() as session:
            repo = DatabaseKnowledgeItemRepository(session)
            if replaces_generation is not None:
                replaced = await repo.delete(
                    item.item_id,
                    commit=False,
                    vector_generation=replaces_generation,
                    published_as_of=replaces_updated_at,
                )
                # A miss under ``replaces_updated_at``, or onto a peer's row of
                # this version, writes nothing (#2244): False, vectors deleted.
                if not replaced and (
                    replaces_updated_at is not None
                    or item.metadata
                    == getattr(await repo.get_by_id(item.item_id), "metadata", None)
                ):
                    await session.rollback()
                    await self._delete_replaced_generation(
                        item.item_id, item.vector_generation
                    )
                    return False
            await repo.create(item, commit=False)
            shares = PostgreSQLShareRepository(session)
            await shares.delete_other_scopes(
                resource_type="knowledge_item",
                resource_id=item.item_id,
                keep=("team", team_id) if team_id else None,
            )
            if team_id and self._share_repo:
                await shares.share(
                    resource_type="knowledge_item",
                    resource_id=item.item_id,
                    scope_type="team",
                    scope_id=team_id,
                    enterprise_id=item.enterprise_id,
                    created_by=created_by,
                )
            await repo.commit()
        if replaced:
            await self._delete_replaced_generation(item.item_id, replaces_generation)
        return True

    async def _delete_replaced_generation(self, item_id: str, generation: str) -> None:
        """Delete ``item_id``'s chunks of ``generation``, a generation its row
        no longer carries (ruling (i) on #2388).

        The one in-process vector delete a writer makes, and only after the
        commit that switched the row away from ``generation`` is KNOWN to have
        landed (or this call's own, after a rolled-back miss): generations are
        never reused, so no row serves those chunks again. Never on a failed
        or in-doubt commit. Best effort: a failure is
        logged and the chunks are left to the generation sweep; nothing is
        raised into the write.
        """
        if not self._vector_store:
            return
        try:
            await self._vector_store.delete_generation(item_id, generation)
        except Exception as exc:
            logger.warning(
                "Could not delete the replaced generation %s of knowledge item %s "
                "(%s); its chunks are never served, and the generation sweep "
                "collects them.",
                generation,
                item_id,
                exception_class_name(exc),
            )

    async def _complete_authored_ingest(
        self,
        item_id: str,
        *,
        created_at: datetime,
        team_id: Optional[str],
        enterprise_id: str,
        created_by: Optional[str],
        record: "Callable[[AsyncSession], Awaitable[bool]]",
        commit_state: _CommitState,
    ) -> None:
        """Complete this call's row and record its caller, in ONE transaction
        (#2394, #2396): the guarded flip of ``ingest_complete``, the team
        share, ``record(session)`` (the caller's own write), then one COMMIT.
        So the runbook is ready only in the commit that records its caller's
        success, and a share stands only beside a complete row.

        ``mark_ingest_complete`` matches the id's row only while it carries
        ``created_at`` and ``ingest_complete`` is false, and any other result
        raises into :meth:`ingest_runbook`'s cleanup. A False ``record``
        raises :class:`IngestNotRecorded` from inside the session block, never
        a return: ``get_db_session`` commits on a normal exit.
        ``commit_state.issued`` is set just before the COMMIT, the first point
        from which a failure may have landed.

        ``PostgreSQLShareRepository.share``, bound to this session, never
        commits. With no share (``team_id`` unset, or no ``_share_repo`` wired,
        which leaves team publishing inert) the flip and the record commit
        alone.

        **Locks.** Until this transaction ends, the UPDATE holds the row's lock
        (PostgreSQL) or the database's writer lock (SQLite). It takes
        ``knowledge_items`` and then ``conversion_drafts`` (``verify_draft``'s
        compare-and-swap), the order ``delete_document`` takes them in
        (``draft_retirement``), so the two form no deadlock pair; an upload's
        record only inserts new rows. The cleanup's guarded delete in
        :meth:`_delete_knowledge_item_row` waits on the lock while its
        statement may run: on PostgreSQL until the ``statement_timeout`` that
        ``get_engine``'s ``begin`` listener sets per transaction
        (``DATABASE_COMMAND_TIMEOUT_SECONDS`` less
        ``DATABASE_STATEMENT_TIMEOUT_MARGIN_SECONDS``, unset when the command
        timeout is 0), and on SQLite until ``busy_timeout`` (5000 ms).

        What a failure can leave is listed in :meth:`ingest_runbook`'s
        docstring.
        """
        from faultmaven.infrastructure.persistence.share_repository import (
            PostgreSQLShareRepository,
        )
        from faultmaven.modules.knowledge.infrastructure.persistence.knowledge_item_repository import (  # noqa: E501
            DatabaseKnowledgeItemRepository,
        )

        async with self._db_session_factory() as session:
            repo = DatabaseKnowledgeItemRepository(session)
            if not await repo.mark_ingest_complete(item_id, created_at=created_at):
                await repo.rollback()
                raise RuntimeError(
                    f"Knowledge item {item_id} was not marked complete: no row "
                    "with this ingest's stamp awaited completion"
                )
            if team_id and self._share_repo:
                await PostgreSQLShareRepository(session).share(
                    resource_type="knowledge_item",
                    resource_id=item_id,
                    scope_type="team",
                    scope_id=team_id,
                    enterprise_id=enterprise_id,
                    created_by=created_by,
                )
            if not await record(session):
                await repo.rollback()
                raise IngestNotRecorded(item_id)
            commit_state.issued = True
            await repo.commit()

    async def reindex_missing_vectors(
        self, item_ids: Sequence[str], *, max_chunks: Optional[int] = None
    ) -> Dict[str, int]:
        """Re-chunk + re-embed an existing row's chunks into the vector store.

        Cross-store repair for an UNSERVED row — a complete ``knowledge_items``
        row with no ChromaDB chunk of its ``vector_generation`` (its chunks
        were lost, or never carried the generation the 022 migration filled
        in, #2388; an authored ingest that died leaves an incomplete row,
        which is not unserved, #2394; the KB bootstrap reconcile pass can
        detect it but cannot fix it without the embedding model). This
        re-derives the vectors from the row's persisted ``content`` using the
        runtime chunker + BGE-M3 and writes them under the row's ``item_id``
        and its current generation, read in the same SELECT as the content —
        the SQL row itself is NEVER touched (it is
        the source of truth and already correct). Per-chunk RAG metadata
        (scope/domain/service/…) is rebuilt by the shared indexing path, so a
        repaired chunk carries the same retrieval filters as a fresh ingest.

        Unlike the pack boot path this DOES load the embedding model. The
        rows' chunks encode together, in ONE KB encode worker on one forced
        ticket of the KB indexing slot (#2055, #2851), so a boot's repair pays
        one model load, not one a row; each row's vectors are then written
        through :meth:`_index_document_in_vector_store`. When that encode
        fails, each row encodes alone, so a bad row fails only itself. ``max_chunks`` bounds
        the work: rows are taken in order until their chunks reach it, the row
        that reaches it included, and the rest are deferred, absent from the
        answer. Re-embedding the whole KB reintroduces the on-pod
        CPU-embedding timeout the prechunked pack exists to avoid.

        Repaired chunks use the runtime chunker/embedder, so their text
        boundaries may differ from the pack's build-time chunks; the vectors are
        BGE-M3 (guarded by the pack model-identity check) so they remain
        query-compatible — a retrievable runbook beats a silently missing one.

        **Only a published row is repaired** (#1966). An unpublished row is
        retired: no KB door admits its chunks (#2397), and the reconcile pass
        collects a built-in's. Re-indexing it would only write vectors nothing
        serves. The reconcile pass already lists published rows only; this
        refusal (logged, nothing written) is the second line, for any caller
        that does not. A delete or unpublish that lands while the vectors are
        written leaves them under a row no door admits: they are never served,
        and never discarded here.

        Returns each attempted row's number of chunks indexed. Fail-safe 0 (no
        raise) when the row is absent or unpublished, its ingest
        never completed (#2394: not an orphan, which the reconcile does not
        list either), no vector store is wired, the embedding
        model is unavailable for the row, or the row fails the indexer's tier,
        tenant or generation check (logged at ERROR with the item id) — leaving the row orphaned for a later boot to
        repair, which the caller counts as a failed repair.

        This is the ONE caller that legitimately tolerates an indexing failure,
        because it runs as a bounded best-effort repair pass during boot and a
        failed repair must not abort startup. It therefore catches each row's
        failure **explicitly**, any exception, and counts that row 0: after
        #945 the tolerance is opt-in and visible here, rather than a
        0-sentinel that every caller silently inherited and only some checked.
        After two consecutive per-row encode failures the rows not yet tried
        are deferred: absent from the answer, retried next boot.

        A re-run under the same generation is idempotent with no delete:
        ChromaDB's ``add`` keeps the chunk already stored under an id and adds
        the rest (chromadb 1.5.8), and the row's content under one generation
        is one text, so the chunks it re-derives carry the same ids. A content
        update that lands during the embed writes a new generation, so the
        chunks this writes are superseded, never served with the new content.
        Caveat (narrow): if ``add_documents`` writes SOME chunks then raises,
        the row is served by a partial set, and the reconcile (which asks
        whether ANY chunk of the generation exists) no longer lists it.
        """
        if isinstance(item_ids, str):
            raise TypeError("reindex_missing_vectors takes a sequence of item ids")
        counts: Dict[str, int] = {}
        repairs: List[tuple] = []
        taken = 0
        for item_id in item_ids:
            if max_chunks is not None and taken >= max_chunks:
                break
            found = await self._repairable_document(item_id)
            if found is None:
                counts[item_id] = 0
                continue
            doc_model, enterprise_id, generation = found
            chunks = self._chunks(doc_model.content)
            if not chunks:
                logger.warning(f"reindex_missing_vectors: {item_id} has no chunks")
                counts[item_id] = 0
                continue
            repairs.append((item_id, doc_model, enterprise_id, generation, chunks))
            taken += len(chunks)
        if not repairs:
            return counts

        from faultmaven.infrastructure.embedding_guard import embed_texts_or_raise

        async def encode(texts: List[str]) -> List[List[float]]:
            # On the KB indexing slot, never refused (#2055): a repair encode
            # still takes turns with an upload's, on this host.
            async with await self._index_ticket(
                texts, principal=SYSTEM_GATE_PRINCIPAL, forced=True
            ) as ticket:
                return await embed_texts_or_raise(
                    texts,
                    subject=f"Repairing {len(texts)} knowledge base chunk(s)",
                    operation="reindex_missing_vectors",
                    ticket=ticket,
                )

        try:
            vectors: Optional[List[List[float]]] = await encode(
                [chunk for *_, chunks in repairs for chunk in chunks]
            )
        except Exception as e:
            # One row can fail the combined encode: each row then encodes
            # alone, so a bad row fails only itself, and each row tried pays
            # one more model load (once: repaired rows persist). Two failures
            # in a row are systemic (a model that will not load, a hung
            # host): the rows not yet tried are deferred.
            logger.warning(
                f"reindex_missing_vectors: one encode failed ({exception_log_name(e)}); per row"
            )
            if len(repairs) == 1:  # the row alone just failed: no second try
                counts[repairs[0][0]] = 0
                return counts
            vectors = None

        at = failed = 0
        for item_id, doc_model, enterprise_id, generation, chunks in repairs:
            if failed == 2:
                logger.warning("reindex_missing_vectors: two failed; the rest deferred")
                break
            try:
                if vectors is None:
                    failed += 1
                    row_vectors = await encode(chunks)
                    failed = 0
                else:
                    row_vectors, at = vectors[at : at + len(chunks)], at + len(chunks)
                counts[item_id] = await self._index_document_in_vector_store(
                    doc_model,
                    prechunked=list(zip(chunks, row_vectors)),
                    enterprise_id=enterprise_id,
                    generation=generation,
                )
            except Exception as e:  # deliberate, documented tolerance: per row
                logger.warning(
                    f"reindex_missing_vectors: repair failed for {item_id}: {exception_log_name(e)} "
                    "— leaving the row orphaned for a later boot to retry"
                )
                counts[item_id] = 0
        return counts

    async def _repairable_document(
        self, item_id: str
    ) -> Optional[tuple[KnowledgeBaseDocument, str, str]]:
        """The row :meth:`reindex_missing_vectors` may repair, as the document
        an ingest builds, its tenant and its generation; None (logged) when
        it is absent, unpublished or incomplete, fails the indexer's tier,
        tenant or generation check, or no vector store is wired."""
        from sqlalchemy import select as _select

        from faultmaven.infrastructure.persistence.models import KnowledgeItemModel

        async with self._db_session_factory() as session:
            found = await session.execute(
                _select(KnowledgeItemModel).where(KnowledgeItemModel.item_id == item_id)
            )
            row = found.scalar_one_or_none()

        if row is None:
            logger.warning(
                f"reindex_missing_vectors: no knowledge_items row for {item_id} — "
                "nothing to repair"
            )
            return None

        if not row.is_published:
            logger.warning(
                "reindex_missing_vectors: %s is unpublished, so retired: no KB "
                "door serves it — refusing to re-index it",
                item_id,
            )
            return None

        if not row.ingest_complete:
            logger.warning(
                "reindex_missing_vectors: %s is an ingest that never completed "
                "(#2394) — refusing to re-index it; the KB bootstrap sweeps it",
                item_id,
            )
            return None

        if not self._vector_store:
            logger.warning(f"reindex_missing_vectors: no vector store for {item_id}")
            return None
        try:
            # The indexer's tier, tenant (#1166, #1168) and generation (#2388)
            # checks, before any work. Not reachable from a real row (the
            # columns are NOT NULL), but the repair promises no raise, so a row
            # that fails one is a failed repair like any other: loud, per row,
            # and never an aborted startup.
            require_write_scope(item_id, row.scope)
            VectorMetadata.require_enterprise_id_value(
                row.enterprise_id, document_id=item_id
            )
            if not (isinstance(row.vector_generation, str) and row.vector_generation):
                raise ValueError(
                    f"names no vector_generation ({row.vector_generation!r})"
                )
        except (KnowledgeBaseError, ValueError) as e:
            logger.error(
                f"reindex_missing_vectors: repair refused for {item_id}: {exception_log_name(e)} — "
                "leaving it orphaned"
            )
            return None
        # Mirror the KnowledgeBaseDocument that ingest_runbook builds from the
        # same fields (knowledge_service.py ~968) so the repaired index is
        # metadata-identical to a normal ingest.
        doc_model = KnowledgeBaseDocument(
            document_id=row.item_id,
            title=row.title,
            content=row.content,
            # item_type is the DURABLE source for document_type: ingest_runbook
            # takes a separate document_type param but does not persist it, so the
            # stored item_type is the faithful reconstruction. For all pack
            # content item_type == "runbook" == the ingest default, so a repaired
            # runbook's chunk metadata matches a fresh ingest exactly.
            document_type=row.item_type,
            tags=list(row.tags) if row.tags else [],
            source_url=row.source_url,
            scope=row.scope,
            owner_id=row.owner_id,
            created_at=to_json_compatible(row.created_at),
            updated_at=to_json_compatible(row.updated_at),
        )
        return doc_model, row.enterprise_id, row.vector_generation

    async def _delete_knowledge_item_row(
        self, item_id: str, *, created_at: datetime
    ) -> Optional[str]:
        """SQL cleanup of a failed authored :meth:`ingest_runbook`: delete the
        row it inserted, only while that row is still incomplete (#2365, #2378,
        #2396), and say what it found. Never its vectors: without the row no
        KB door admits them (#2397). Never a share: one is written only in the
        transaction that completes its row, so an incomplete row has none.

        The DELETE matches only the row carrying ``created_at``, the value
        that call stamped, with ``ingest_complete`` false: a row another call
        created under the id stays, and so does a row this call completed. A
        completing transaction still open holds the row's lock (PostgreSQL) or
        the writer lock (SQLite), which the DELETE waits for; it then matches
        the row only if that transaction did not commit. So it decides an
        in-doubt completion:

        * ``_DELETED``: it matched the row; no completion of it landed.
        * ``_COMPLETED``: it matched nothing, and the row carrying the stamp is
          complete: the completion landed, with its caller's record.
        * ``_ABSENT``: it matched nothing, and no complete row carries the
          stamp.
        * ``None``: the DELETE, or the read after it, raised.

        The DELETE is its session's first statement, and the read of the
        row's completion follows it: the DELETE is what waits for the
        completing transaction to end, and a read does not (a WAL reader, or a
        READ COMMITTED one, never blocks on a writer), so a read first would
        see the row as it stood before that transaction. A fresh session, so
        the failed transaction's connection is not reused;
        ``AbortOnCancelConnection`` invalidates a broken one. Shielded from
        cancellation: it runs on the path a cancellation takes, and an anyio
        scope (the one ``BaseHTTPMiddleware`` runs a route in) cancels every
        await that is not. Errors are logged, not raised: the caller decides
        what to raise.
        """
        from faultmaven.modules.knowledge.infrastructure.persistence.knowledge_item_repository import (
            DatabaseKnowledgeItemRepository,
        )

        with anyio.CancelScope(shield=True):
            deleted: Optional[bool] = None
            complete: Optional[bool] = None
            try:
                async with self._db_session_factory() as session:
                    repo = DatabaseKnowledgeItemRepository(session)
                    deleted = await repo.delete(
                        item_id, created_at=created_at, only_incomplete=True
                    )
                    if not deleted:
                        complete = await repo.is_ingest_complete(
                            item_id, created_at=created_at
                        )
            except Exception as cleanup_err:
                if deleted is None or (not deleted and complete is None):
                    logger.warning(
                        "Ingesting knowledge item %s failed, and the cleanup's "
                        "%s failed too (%s); %s",
                        item_id,
                        "row delete" if deleted is None else "read of the row",
                        exception_class_name(cleanup_err),
                        (
                            "any incomplete row it wrote may still stand."
                            if deleted is None
                            else "its row was not matched, and whether its "
                            "completion landed is unknown."
                        ),
                    )
                    return None
                # The row step completed (the delete commits before it
                # returns); only closing its session failed.
                logger.warning(
                    "Ingesting knowledge item %s failed, and closing its "
                    "cleanup's session failed (%s) after the row step "
                    "completed.",
                    item_id,
                    exception_class_name(cleanup_err),
                )
        if deleted:
            return _DELETED
        return _COMPLETED if complete else _ABSENT

    async def get_request_receipt(
        self, key: KbReceiptKey
    ) -> Optional[KbRequestReceipt]:
        """A keyed upload's receipt, or ``None`` (#2433)."""
        return await read_receipt(self._db_session_factory, key)

    # API-compatible methods that match the router expectations
    async def upload_document(
        self,
        content: str,
        title: str,
        document_type: str,
        scope: str,
        tags: Optional[List[str]] = None,
        source_url: Optional[str] = None,
        category: Optional[str] = None,
        description: Optional[str] = None,
        owner_id: Optional[str] = None,
        team_id: Optional[str] = None,
        receipt_key: Optional[KbReceiptKey] = None,
    ) -> Dict[str, Any]:
        """Upload document: publish it through :meth:`ingest_runbook`, whose
        completing transaction also writes its upload, conversion job and
        verified draft rows, and, for a keyed upload, its receipt
        (``receipt_key``, #2433): the response this returns, so a retry under
        the key replays the same body.

        Everything this publishes becomes a ``KnowledgeItemType.RUNBOOK`` (see
        :meth:`ingest_runbook`) and the ``ConversionDraftModel`` written below
        claims ``validation_passed=True``. The structural gate is enforced HERE
        (#1214), before the first side effect, not at the route, so every caller
        gets it and the ``validation_passed`` claim is one this method has
        actually checked.

        The rows are written after the item they name exists, never before
        (#2365): the draft's ``knowledge_item_id`` is a foreign key, enforced on
        every deployment. They are the ``record`` of :meth:`ingest_runbook`, in
        the one transaction that completes the item (#2396), so the upload is
        the item with its rows, or neither; a failure leaves what that
        method's docstring lists.

        Args:
            title: Redacted with the sanitizer before it is written anywhere
                (#1981), so the upload row, the draft row, the
                ``knowledge_items`` row, the vectors and the response all carry
                the same scrubbed text.
            scope: REQUIRED knowledge tier — ``global`` | ``team`` |
                ``personal``. No default (#1166); see
                :meth:`ingest_runbook`, which this delegates to.

        Raises:
            RunbookQualityError: the content fails the runbook quality gate,
                or its body holds a credential (``ingest_runbook``, #2012); 422
                at the API boundary. Either is raised before any row is
                written, so a refusal leaves nothing behind and needs no
                compensation.
            ValidationException: the content is over the draft bound
                (#1950); 422, raised before anything is written.
            IndexAdmissionRefused: indexing the content would not fit the
                request window (413, or 503 behind other indexing; #2055).
                Nothing is written, the receipt included.
            KbReceiptExistsError: another upload under ``receipt_key``
                published first; nothing of this one was. Classified after
                the completing session has closed, by reading the receipt
                back: a second session inside the first deadlocks a pool of
                one connection.
        """
        try:
            import uuid as _uuid

            from faultmaven.utils.frontmatter import extract_frontmatter_metadata
            from faultmaven.utils.runbook_id import authored_item_id

            # Line endings, before the gate and before any write (#1403). This
            # is the publish choke point, which is why the quality gate was
            # moved here in #1214 — and the same argument applies: routes
            # multiply, this does not.
            #
            # Placed here rather than only at the request boundary because this
            # method owns what gets STORED: ``content`` below becomes the
            # ``knowledge_items.content`` row, the draft row's ``content``,
            # ``size_bytes`` AND the ChromaDB chunks. Normalising only for
            # matching would leave the authoring gate measuring an LF document
            # while the chunker
            # chunked a CRLF one — the gate's "measured exactly as the chunker
            # sees it" claim (``_validate_cause_chunk_boundaries``) would become
            # false, silently.
            content = normalize_line_endings(content)

            # The draft bound (#1950), ahead of the gate's CPU: this text becomes
            # a draft row, and one over the bound could never be saved back.
            # Refused before anything is minted or ingested; 422.
            ensure_draft_content_within_bound(content)

            from faultmaven.infrastructure.persistence.models import (
                ConversionDraftModel,
                ConversionJobModel,
                KnowledgeItemModel,
                UploadedFileModel,
            )

            # Refused at once too: the title's own bound, its column's.
            require_title_fits(title, KnowledgeItemModel.title)

            # The quality gate, before the id is minted and before any row
            # exists. A refusal must leave nothing behind, which is only free
            # if nothing has happened yet.
            #
            # In a worker its deadline stops (#2661), the ONLY place the full
            # gate runs: the upload route's second pass was deleted (#1214
            # review). The score it returns is stored with the draft row, so
            # reading the draft never runs the gate.
            quality, security = await aenforce_runbook_quality(
                content, principal=owner_id or SYSTEM_GATE_PRINCIPAL
            )

            # The title, once, before the first write: the upload row's
            # ``filename``, the draft row's ``title`` and the response are
            # written from it, not from the copy ``ingest_runbook`` scrubs for
            # its own row, so they would otherwise hold the text the
            # ``knowledge_items`` row does not (#1981). Still nothing written,
            # so a title that cannot be scrubbed leaves nothing behind.
            #
            # Cut to the item's column in the same breath (``String(512)``), so
            # every copy and the response name the title the item stores.
            title = await sanitize_item_title(
                self._sanitizer, title, KnowledgeItemModel.title
            )
            # The two ``String(255)`` copies are scrubbed again to their own
            # column, never cut from the scrubbed text blind: see
            # ``sanitize_item_title``.
            draft_title = await sanitize_item_title(
                self._sanitizer, title, ConversionDraftModel.title
            )
            filename = await sanitize_item_title(
                self._sanitizer, title, UploadedFileModel.filename
            )

            # 16-hex authored id — must NOT match the 12-hex built-in pattern, or
            # the bootstrap orphan-prune would delete this user runbook on redeploy.
            document_id = authored_item_id()
            created_at = datetime.now(timezone.utc)

            # Extract metadata from frontmatter
            fm_meta = extract_frontmatter_metadata(content)
            # ConversionDraftModel.tags is a TagsArray TypeDecorator expecting
            # list[str]. Pass the list shape directly; the decorator handles
            # cross-dialect serialization.
            tags_list: Optional[List[str]] = list(tags) if tags else None

            # Both conversion_jobs / uploaded_files / knowledge_items require
            # enterprise_id NOT NULL — fall back to the single-tenant default
            # when no explicit enterprise is in scope. Resolved once, because
            # ingest_runbook and the rows below both need it.
            # The enterprise the SESSION is bound to, never a hardcoded
            # sentinel (#1143). This path used to be unreachable under
            # TENANT_PROVIDER=multi — the route refused every upload with the
            # platform-tier gate — so stamping the Standalone sentinel was
            # harmless. #1377 makes personal and team uploads reachable under
            # multi, and `writable_enterprise_id`'s own docstring names the
            # failure that would follow: "under TENANT_PROVIDER=multi it is not
            # the caller's tenant but the sentinel enterprise, so PostgreSQL
            # rejects the INSERT with new row violates row-level security
            # policy" — and on SQLite, which has no RLS, it would silently
            # write the row into a foreign tenant instead.
            enterprise_id = writable_enterprise_id(None)

            # The rows' ids (synthetic draft, immediately verified).
            conversion_id = f"conv_{_uuid.uuid4().hex[:12]}"
            draft_id = f"draft_{_uuid.uuid4().hex[:12]}"
            source_file_id = f"file_{_uuid.uuid4().hex[:12]}"

            # One body: what this returns, and what a keyed upload's receipt
            # stores for its retry to replay.
            response = {
                "document_id": document_id,
                "status": "completed",
                "metadata": {
                    "title": title,
                    "document_type": document_type,
                    "category": category or document_type,
                    "tags": tags or [],
                    "created_at": to_json_compatible(created_at),
                },
            }

            async def record(session) -> bool:
                """The upload, job and verified draft rows, in the transaction
                that completes the item they name (#2396)."""
                # ``conversion_jobs.source_file_id`` is a FK to
                # ``uploaded_files``. Create the upload row first.
                session.add(
                    UploadedFileModel(
                        file_id=source_file_id,
                        enterprise_id=enterprise_id,
                        case_id=None,  # KB-bound, not case-bound
                        uploaded_by=owner_id,
                        # The title, which is what this upload has for a name:
                        # nothing is written to a file (#1950).
                        filename=filename,
                        size_bytes=len(content.encode()),
                        content_type="text/markdown",
                        # A storage-backend key or NULL, never a path: the text is
                        # in the draft row below and in ``knowledge_items``, not
                        # in a backend, so there is no key to store (#836).
                        storage_ref=None,
                        upload_source="conversion_source",
                        uploaded_at_turn=0,
                    )
                )
                await session.flush()
                session.add(
                    ConversionJobModel(
                        id=conversion_id,
                        user_id=owner_id,  # NULL if anonymous; FK SET NULL
                        enterprise_id=enterprise_id,
                        scope=scope,
                        status="completed",
                        source_file_id=source_file_id,
                        source_type="document",
                        failure_modes_detected=0,
                        analysis_result={},
                        created_at=created_at,
                        completed_at=created_at,
                    )
                )
                session.add(
                    ConversionDraftModel(
                        id=draft_id,
                        enterprise_id=enterprise_id,
                        conversion_id=conversion_id,
                        runbook_id=document_id,
                        title=draft_title,
                        content=content,
                        status="verified",
                        source_type="document",
                        validation_passed=True,
                        quality_score=quality.overall,
                        quality_details=quality.model_dump(),
                        knowledge_item_id=document_id,
                        domain=fm_meta.get("domain"),
                        service=fm_meta.get("service"),
                        severity=fm_meta.get("severity"),
                        tags=tags_list,
                        document_type=document_type,
                        created_at=created_at,
                        verified_at=created_at,
                        verified_by=owner_id,  # NULL if anonymous; FK SET NULL
                    )
                )
                if receipt_key is not None:
                    add_receipt(
                        session,
                        receipt_key,
                        response=response,
                        knowledge_item_id=document_id,
                    )
                await session.flush()
                return True

            # Published and recorded in one transaction (#2396): the draft row
            # names the item through a foreign key enforced on every
            # deployment (#2365), so ``record`` runs once the item's row
            # exists, and the item is ready only in the commit that writes
            # these rows. ``ingest_runbook``'s docstring lists what a failure
            # leaves.
            #
            # upload_document is called by anonymous / non-verified upload
            # paths, so verified_by is None (verification_level defaults to
            # EXPERIMENTAL inside ingest_runbook).
            try:
                chunks_created = await self.ingest_runbook(
                    document_id=document_id,
                    title=title,
                    content=content,
                    enterprise_id=enterprise_id,
                    document_type=document_type,
                    tags=tags,
                    source_url=source_url,
                    scope=scope,
                    owner_id=owner_id,
                    team_id=team_id,
                    verified_by=None,
                    record=record,
                    security=security,
                )
            except IntegrityError as refused:
                # ``record``'s flush, before the COMMIT, so the cleanup has
                # already deleted this upload's incomplete row.
                if receipt_key is not None and await read_receipt(
                    self._db_session_factory, receipt_key
                ):
                    raise KbReceiptExistsError(
                        receipt_key.route_name, receipt_key.idempotency_key
                    ) from refused
                raise

            logger.info(
                f"Uploaded document {document_id}: {chunks_created} chunks indexed"
            )

            return response

        except (
            RunbookQualityError,
            ValidationException,
            KbReceiptExistsError,
            IndexAdmissionRefused,
            GateUnavailable,
        ):
            # A refused draft is a client-side outcome (422, the draft bound's
            # included, #3166), not a service fault, and so is a document the
            # indexing window refused (413/503, #2055). Logged as a warning by
            # the global handler; re-raised here without the "Failed to upload
            # document" ERROR line, which would otherwise make every rejected
            # paste look like an outage. A duplicate under a published key is
            # answered with its receipt.
            raise
        except Exception as e:
            # The class, never the text: a failed INSERT's text carries its
            # parameters, the document's content among them.
            logger.error("Failed to upload document: %s", exception_class_name(e))
            raise

    async def list_documents(
        self,
        document_type: Optional[str] = None,
        tags: Optional[List[str]] = None,
        scope: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
        user: Optional[Any] = None,
        team_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """List published runbooks from knowledge_items with RBAC filtering.

        ``knowledge_items`` is the source of truth for the published runbook
        inventory — both bootstrap built-ins and verify_draft promotions land
        there. ``conversion_drafts`` is only the review queue (Drafts tab).
        RBAC (org + personal/team isolation) is enforced in-query by the
        repository; tag/scope filtering and pagination are applied here over
        the already tenant-isolated set.
        """
        try:
            from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
            from faultmaven.modules.knowledge.domain.models.knowledge_item import (
                KnowledgeItemType,
            )
            from faultmaven.modules.knowledge.infrastructure.persistence.knowledge_item_repository import (  # noqa: E501
                DatabaseKnowledgeItemRepository,
            )

            enterprise_id = (
                getattr(user, "enterprise_id", None) or STANDALONE_ENTERPRISE_ID
            )
            user_id = getattr(user, "user_id", None) if user else None

            item_type = None
            if document_type:
                try:
                    item_type = KnowledgeItemType(document_type)
                except ValueError:
                    # Unknown type → no matching items (mirrors legacy empty
                    # result for an unrecognized document_type filter).
                    logger.info(
                        f"Unknown document_type filter '{document_type}' — "
                        "no matching items"
                    )
                    return {
                        "documents": [],
                        "total_count": 0,
                        "limit": limit,
                        "offset": offset,
                        "filters": {
                            "document_type": document_type,
                            "tags": tags,
                            "scope": scope,
                        },
                        "scope_counts": {"global": 0, "team": 0, "personal": 0},
                    }

            async with self._db_session_factory() as session:
                repo = DatabaseKnowledgeItemRepository(session)
                items = await repo.list_for_inventory(
                    enterprise_id=enterprise_id,
                    user_id=user_id,
                    team_ids=team_ids,
                    item_type=item_type,
                )

            # DTO build + tag filter over the RBAC-isolated set. Response shape
            # is the legacy conversion_drafts path's plus the two trust fields
            # (verification_level / verification_status, #878) — an additive
            # change, so the dashboard needs no contract change;
            # conversion-pipeline metadata (domain/service/severity/
            # quality_score) is null for built-ins, which never went through
            # that pipeline.
            all_documents: List[Dict[str, Any]] = []
            for item in items:
                tag_list = list(item.tags) if item.tags else []

                # Tag filter
                if tags and not any(t in tag_list for t in tags):
                    continue

                meta = item.metadata or {}
                all_documents.append(
                    {
                        "document_id": item.item_id,
                        "title": item.title,
                        "document_type": item.item_type.value,
                        "tags": tag_list,
                        "scope": item.scope.value,
                        "owner_id": item.owner_id,
                        "source_url": item.source_url,
                        "created_at": (
                            item.created_at.isoformat() if item.created_at else ""
                        ),
                        "updated_at": (
                            item.updated_at.isoformat() if item.updated_at else ""
                        ),
                        "metadata": {
                            "domain": meta.get("domain"),
                            "service": meta.get("service"),
                            "severity": meta.get("severity"),
                            "quality_score": meta.get("quality_score"),
                        },
                        **KnowledgeService._verification_fields(item),
                    }
                )

            # Scope counts (before scope filter)
            scope_counts = {"global": 0, "team": 0, "personal": 0}
            for doc in all_documents:
                s = doc.get("scope", "global")
                if s in scope_counts:
                    scope_counts[s] += 1

            # Apply explicit scope filter
            filtered_docs = (
                [d for d in all_documents if d.get("scope") == scope]
                if scope
                else all_documents
            )

            total = len(filtered_docs)
            paginated_docs = filtered_docs[offset : offset + limit]

            logger.info(f"Listed {len(paginated_docs)} documents (total: {total})")

            return {
                "documents": paginated_docs,
                "total_count": total,
                "limit": limit,
                "offset": offset,
                "filters": {
                    "document_type": document_type,
                    "tags": tags,
                    "scope": scope,
                },
                "scope_counts": scope_counts,
            }

        except Exception as e:
            logger.error(f"Failed to list documents: {exception_log_name(e)}")
            # Degraded-but-successful return: callers key on `error` being
            # present, so the shape is kept — but the value is a static
            # message, never the exception text (#866). A driver raises with
            # the connection URI in its message, and this body is reachable
            # with no credentials (the route takes optional auth). The log
            # line above is where the driver text belongs.
            return {
                "documents": [],
                "total_count": 0,
                "limit": limit,
                "offset": offset,
                "error": "Failed to list documents",
            }

    @staticmethod
    def _document_dto(item: Any) -> Dict[str, Any]:
        """Build the single-document DTO from a ``KnowledgeItem``.

        Mirrors the ``list_documents`` DTO shape with a ``content`` field
        added. One builder so the scoped and unscoped reads can never return
        different shapes for the same row.
        """
        meta = item.metadata or {}
        return {
            "document_id": item.item_id,
            "title": item.title,
            "content": item.content,
            "document_type": item.item_type.value,
            "tags": list(item.tags) if item.tags else [],
            "scope": item.scope.value,
            "owner_id": item.owner_id,
            "source_url": item.source_url,
            "created_at": item.created_at.isoformat() if item.created_at else "",
            "updated_at": item.updated_at.isoformat() if item.updated_at else "",
            "metadata": {
                "domain": meta.get("domain"),
                "service": meta.get("service"),
                "severity": meta.get("severity"),
                "quality_score": meta.get("quality_score"),
            },
            **KnowledgeService._verification_fields(item),
        }

    @staticmethod
    def _verification_fields(item: Any) -> Dict[str, Any]:
        """The trust fields every document read carries (#878).

        One helper for ``list_documents`` and ``_document_dto`` so the two
        shapes cannot drift; the status comes from the one rule,
        ``KnowledgeItem.get_verification_status``.
        """
        return {
            "verification_level": int(item.verification_level),
            "verification_status": item.get_verification_status(),
        }

    async def get_document(self, document_id: str) -> Optional[Dict[str, Any]]:
        """Get a published runbook by ID from knowledge_items — UNSCOPED.

        Content comes from the stored row (``knowledge_items.content``), not
        from disk — the row is the source of truth for the published
        inventory.

        This is the trusted load: it applies no requester scope, so the write
        routes can evaluate the write policy against the real row (the
        single-tenant operator override has to work on documents the operator
        cannot list) and internal ingestion can read any row. Actor-facing
        reads must use :meth:`get_document_visible` instead.
        """
        try:
            if not document_id:
                return None

            from faultmaven.modules.knowledge.infrastructure.persistence.knowledge_item_repository import (  # noqa: E501
                DatabaseKnowledgeItemRepository,
            )

            async with self._db_session_factory() as session:
                repo = DatabaseKnowledgeItemRepository(session)
                item = await repo.get_by_id(document_id)

            if item is None:
                return None

            return self._document_dto(item)

        except Exception as e:
            logger.error(
                f"Failed to get document {document_id}: {exception_log_name(e)}"
            )
            return None

    async def get_document_visible(
        self,
        document_id: str,
        user: Optional[Any] = None,
        team_ids: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Get a runbook by ID, scoped to what the requester may see (#867).

        The actor-facing counterpart of :meth:`get_document`: RBAC is enforced
        in-query by ``get_visible_by_id`` (global ∪ own-org owned ∪ own-org
        shared-to-my-teams), and ``enterprise_id`` is sourced exactly as
        ``list_documents`` sources it. Returns None both for an absent id and
        for one the requester cannot see, so callers cannot distinguish the
        two.

        Rejected alternative: scoping ``get_document`` itself — it is the
        trusted load behind the write-policy check and internal ingestion, so
        scoping it would break the operator override and push visibility
        decisions into callers that have no actor.
        """
        try:
            if not document_id:
                return None

            from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
            from faultmaven.modules.knowledge.infrastructure.persistence.knowledge_item_repository import (  # noqa: E501
                DatabaseKnowledgeItemRepository,
            )

            enterprise_id = (
                getattr(user, "enterprise_id", None) or STANDALONE_ENTERPRISE_ID
            )
            user_id = getattr(user, "user_id", None) if user else None

            async with self._db_session_factory() as session:
                repo = DatabaseKnowledgeItemRepository(session)
                item = await repo.get_visible_by_id(
                    document_id,
                    enterprise_id=enterprise_id,
                    user_id=user_id,
                    team_ids=team_ids,
                )

            if item is None:
                return None

            return self._document_dto(item)

        except Exception as e:
            logger.error(
                f"Failed to get visible document {document_id}: {exception_log_name(e)}"
            )
            return None

    async def visible_document_ids(
        self,
        document_ids: List[str],
        user: Optional[Any] = None,
        team_ids: Optional[List[str]] = None,
    ) -> Set[str]:
        """The subset of ``document_ids`` the requester may read, in one query.

        The batched counterpart of :meth:`get_document_visible`, with the same
        rule and the same ``enterprise_id`` sourcing: an id is in the result iff
        ``get_document_visible`` would return its document. Fails CLOSED: any
        error answers the empty set, so a caller gating on it withholds rather
        than discloses (#1919).
        """
        ids = [d for d in document_ids if d]
        if not ids:
            return set()
        try:
            from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
            from faultmaven.modules.knowledge.infrastructure.persistence.knowledge_item_repository import (  # noqa: E501
                DatabaseKnowledgeItemRepository,
            )

            enterprise_id = (
                getattr(user, "enterprise_id", None) or STANDALONE_ENTERPRISE_ID
            )
            user_id = getattr(user, "user_id", None) if user else None

            async with self._db_session_factory() as session:
                repo = DatabaseKnowledgeItemRepository(session)
                return await repo.visible_item_ids(
                    ids,
                    enterprise_id=enterprise_id,
                    user_id=user_id,
                    team_ids=team_ids,
                )

        except Exception as e:
            logger.error(
                f"Failed to resolve visible document ids: {exception_log_name(e)}"
            )
            return set()

    async def _search_attributes(
        self,
        enterprise_id: Optional[str],
        user_id: Optional[str],
        team_ids: Optional[List[str]],
        item_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """The search attributes of the rows the caller may list, by item id
        (``list_search_attributes``), under the enterprise the full-text route
        reads: every such row, or those among ``item_ids``. A failed read
        raises ``KnowledgeBaseError``, as the admission check's does."""
        from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
        from faultmaven.modules.knowledge.infrastructure.persistence.knowledge_item_repository import (  # noqa: E501
            DatabaseKnowledgeItemRepository,
        )

        try:
            async with self._db_session_factory() as session:
                rows = await DatabaseKnowledgeItemRepository(
                    session
                ).list_search_attributes(
                    enterprise_id or STANDALONE_ENTERPRISE_ID,
                    user_id,
                    team_ids,
                    item_ids=item_ids,
                )
        except Exception as e:
            logger.error(
                "KB search attributes read failed (%s); the search is refused",
                exception_class_name(e),
            )
            raise KnowledgeBaseError(
                "The knowledge base could not read its documents' records, so no "
                "document was retrieved. This is not a result of zero matches.",
                error_code="KNOWLEDGE_ADMISSION_UNAVAILABLE",
            ) from e
        return {row.item_id: row for row in rows}

    async def _search_narrowed(
        self, query: str, k: int, batch_filters: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """The ``k`` best hits under ``batch_filters``, the filters
        ``search_documents`` builds (its scope filter and one batch of ids
        each): one query per filter, best first, ties by chunk id. The merge is
        exact against each batch's admitted top ``k``; each batch deepens on
        its own, so admission can leave a batched answer holding a hit one
        query would have cut at its deepening bound. The query is embedded
        once for every batch. It composes no clause: it forwards each filter
        as it was built."""
        from faultmaven.infrastructure.embedding_guard import embed_query_or_raise

        embedding = None
        if len(batch_filters) > 1:
            embedding = await embed_query_or_raise(
                query, subject="Knowledge base search", operation="search", log=logger
            )
        hits: List[Dict[str, Any]] = []
        for batch_filter in batch_filters:
            hits += await self._vector_store.search(
                collection_name=KB_COLLECTION,
                query=query,
                k=k,
                where=batch_filter,
                query_embedding=embedding,
                admit=self.admitted_generations,
            )
        hits.sort(key=lambda r: (-r.get("score", 0.0), str(r.get("id"))))
        return hits[:k] if len(batch_filters) > 1 else hits

    async def admitted_generations(self, document_ids: Sequence[str]) -> Dict[str, str]:
        """Of ``document_ids``, each whose row is complete and published,
        mapped to the ``vector_generation`` it carries: the KB retrieval
        admission check every door applies (#2397, #2388), in one SELECT with
        no caller identity (under RLS the session's read policy can only
        narrow it).

        Unlike :meth:`visible_document_ids` it never answers a failure with
        the empty set, which would read as "nothing found" (#943, #944): every
        ``Exception`` is raised as ``KnowledgeBaseError``
        (``KNOWLEDGE_ADMISSION_UNAVAILABLE``); a cancellation passes through.
        """
        ids = [d for d in document_ids if d]
        if not ids:
            return {}
        from faultmaven.modules.knowledge.infrastructure.persistence.knowledge_item_repository import (  # noqa: E501
            DatabaseKnowledgeItemRepository,
        )

        try:
            async with self._db_session_factory() as session:
                return await DatabaseKnowledgeItemRepository(
                    session
                ).admitted_generations(ids)
        except Exception as e:
            logger.error(
                "KB admission check failed (%s); the read is refused",
                exception_class_name(e),
            )
            raise KnowledgeBaseError(
                "The knowledge base could not check which documents are "
                "published, so no document was retrieved. This is not a result "
                "of zero matches.",
                error_code="KNOWLEDGE_ADMISSION_UNAVAILABLE",
            ) from e

    async def get_relevant_snippet(
        self,
        document_id: str,
        query: str,
        max_lines: int = 5,
    ) -> Optional[Dict[str, Any]]:
        """Pick the document window that best matches a query, LEXICALLY.

        Splits the document into consecutive ``max_lines`` windows and scores
        each by word overlap with the query, plus a bonus when the query
        appears verbatim. **No embedding and no vector search happen here** —
        the ranking is Python string matching over the live document text, so
        a window that repeats the query's words outranks a paraphrase that
        shares none of them.

        That is deliberate, not a stand-in for something better (#1288):

        * The response is a ``line_start``/``line_end`` range over the text as
          it is stored. The KB's vectors are 512-token chunks with 50-token
          overlap carrying no line numbers, so they cannot answer this shape
          without re-deriving offsets — and overlapping chunks make that
          mapping ambiguous.
        * This backs a hover card. Embedding the windows per hover would put a
          BGE-M3 load (about 15 s, behind a process-wide lock) on a pointer
          movement.
        * A document can be published with its vectors missing — that is what
          :meth:`reindex_missing_vectors` repairs. The hover card still has to
          render, and a lexical window always can.

        This used to be gated on ``if self._vector_store:`` while doing the
        same string matching inside the gate. The store was truthiness-tested
        and never called, so the only thing the gate decided was *which* of two
        lexical algorithms ran — the same query on the same document returned a
        different window depending on whether a vector store happened to be
        configured. The gate is gone; the window scoring below is now what
        every deployment gets.

        Args:
            document_id: Document identifier
            query: User's query to find relevant content
            max_lines: Maximum lines to return in the snippet

        Returns:
            Dict with snippet, line_start, line_end, relevance_score
            or None if the document is not found or has no content.
        """
        try:
            # Get the full document
            document = await self.get_document(document_id)
            if not document:
                return None

            content = document.get("content", "")
            if not content:
                return None

            lines = content.split("\n")
            total_lines = len(lines)

            # Rank consecutive line windows by overlap with the query.
            chunk_size = max_lines
            chunks = []
            for i in range(0, total_lines, chunk_size):
                chunk_lines = lines[i : i + chunk_size]
                chunk_text = "\n".join(chunk_lines)
                if chunk_text.strip():
                    chunks.append(
                        {
                            "text": chunk_text,
                            "line_start": i + 1,
                            "line_end": min(i + chunk_size, total_lines),
                        }
                    )

            if not chunks:
                return None

            best_chunk = None
            best_score = 0.0
            query_lower = fold_text(query)
            # The same tokenizer the /documents/search scorer uses. Splitting on
            # whitespace made "timeout." a single token, so a query for
            # "timeout" missed the line that mentioned it — two lexical paths
            # documented in near-identical words behaving differently.
            query_words = set(_tokenize(query))

            for chunk in chunks:
                chunk_lower = fold_text(chunk["text"])
                chunk_words = set(_tokenize(chunk["text"]))

                # Calculate word overlap score
                overlap = len(query_words & chunk_words)
                if overlap > 0:
                    score = overlap / len(query_words)
                    # Bonus for exact phrase match
                    if query_lower in chunk_lower:
                        score += 0.5

                    if score > best_score:
                        best_score = score
                        best_chunk = chunk

            if best_chunk:
                return {
                    "snippet": best_chunk["text"],
                    "line_start": best_chunk["line_start"],
                    "line_end": best_chunk["line_end"],
                    "relevance_score": min(best_score, 1.0),
                }

            # Nothing overlapped a whole window: centre one on the FIRST line
            # containing the query verbatim, else fall back to the head of the
            # document. First, not last — the score below is the constant 1.0
            # and the guard is strict, so every later hit compares 1.0 < 1.0
            # and loses. That is fine as behaviour (the earliest mention is as
            # good an anchor as any) but it was previously commented as "last",
            # which is the kind of comment-vs-code drift this whole change is
            # about.
            best_start = 0
            best_score = 0.0

            for i, line in enumerate(lines):
                if query_lower in fold_text(line):
                    score = 1.0
                    if best_score < score:
                        best_score = score
                        best_start = max(0, i - max_lines // 2)

            end_line = min(best_start + max_lines, total_lines)
            snippet = "\n".join(lines[best_start:end_line])

            return {
                "snippet": snippet,
                "line_start": best_start + 1,
                "line_end": end_line,
                "relevance_score": best_score if best_score > 0 else None,
            }

        except Exception as e:
            logger.error(
                f"Failed to get relevant snippet for {document_id}: {exception_log_name(e)}"
            )
            return None

    async def search_documents(
        self,
        query: str,
        document_type: Optional[str] = None,
        category: Optional[str] = None,
        tags: Optional[List[str]] = None,
        limit: int = 10,
        similarity_threshold: Optional[float] = None,
        rank_by: Optional[str] = None,
        user: Optional[Any] = None,
        team_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Semantic search using vector embeddings with RBAC scope filtering.

        Builds a scope filter from the requesting user's accessible scopes
        (personal + team memberships + global) and issues a vector search
        against the KB collection, row-checked by
        :meth:`admitted_generations` (#2397): a chunk whose parent has no
        complete, published row is never returned. Falls back to
        fulltext_search_documents() when no vector store is available. When
        the store or the check cannot run, the answer is the "unavailable"
        body, never zero results.
        """

        if not self._vector_store:
            return await self.fulltext_search_documents(
                query=query,
                document_type=document_type,
                category=category,
                tags=tags,
                limit=limit,
                similarity_threshold=similarity_threshold,
                rank_by=rank_by,
                user=user,
                # Without this the vectorless fallback saw a narrower corpus
                # than the vector path it stands in for: the scope filter
                # resolves shared-to-my-teams, and dropping team_ids here made
                # team-shared runbooks invisible whenever the store was absent.
                team_ids=team_ids,
            )

        try:
            user_id = getattr(user, "user_id", None) if user else None
            may_read_content = _may_read_document_content(user)

            # Resolve the "shared-to-my-teams" arm from the share table (source
            # of truth), then build the visible-id allowlist filter
            # (global ∪ owned ∪ shared), each arm conjuncted with the caller's
            # enterprise (#1775). ADR-013 §D4 / ADR-011 D3. The share rows are
            # matched against the caller's own enterprise, so a row stamped
            # with a foreign tenant never widens this filter.
            enterprise_id = getattr(user, "enterprise_id", None) if user else None
            shared_ids = await resolve_shared_kb_ids(
                self._share_repo, team_ids, enterprise_id
            )
            scope_filter: Dict[str, Any] = build_kb_scope_filter(
                user_id, shared_ids, enterprise_id=enterprise_id
            )

            if document_type:
                scope_filter = {
                    "$and": [scope_filter, {"document_type": document_type}]
                }

            # What narrows, orders and labels a hit is the row's, not the
            # chunk's: category and tags are edited after indexing. A row
            # narrowing narrows the query itself, to the matching rows' ids,
            # so a small category ranked below the store's deepening is found.
            # Every chunk carries ``parent_document_id`` (its one writer,
            # ``_index_document_in_vector_store``), as the scope filter's team
            # arm already relies on.
            rows = None
            if category or tags:
                rows = await self._search_attributes(enterprise_id, user_id, team_ids)
                matching = [
                    row.item_id
                    for row in rows.values()
                    if _row_matches(category, tags, row.category, row.tags)
                ]
                if not matching:
                    return {"query": query, "total_results": 0, "results": []}
                # One filter per batch of ids (sorted, so the batches are the
                # same on every call): a bounded ``$in`` each (SQLite's
                # bound-variable limit, the HTTP client's body).
                matching.sort()
                vector_results = await self._search_narrowed(
                    query,
                    limit * 3,
                    [
                        {
                            "$and": [
                                scope_filter,
                                {
                                    "parent_document_id": {
                                        "$in": matching[at : at + _NARROW_BATCH_IDS]
                                    }
                                },
                            ]
                        }
                        for at in range(0, len(matching), _NARROW_BATCH_IDS)
                    ],
                )
            else:
                vector_results = await self._vector_store.search(
                    collection_name=KB_COLLECTION,
                    query=query,
                    k=limit * 3,
                    where=scope_filter,
                    admit=self.admitted_generations,
                )

            if similarity_threshold is not None:
                vector_results = [
                    r
                    for r in vector_results
                    if r.get("score", 0.0) >= similarity_threshold
                ]

            if rows is None:
                hit_ids = {
                    chunk_parent_id(r.get("id"), r.get("metadata"))
                    for r in vector_results
                }
                hit_ids.discard(None)
                rows = (
                    await self._search_attributes(
                        enterprise_id, user_id, team_ids, item_ids=sorted(hit_ids)
                    )
                    if hit_ids
                    else {}
                )

            def row_of(result: Dict[str, Any]) -> Optional[Any]:
                return rows.get(
                    chunk_parent_id(result.get("id"), result.get("metadata"))
                )

            if rank_by == "priority":
                vector_results.sort(
                    key=lambda r: (
                        _priority_order(getattr(row_of(r), "priority", None)),
                        -r.get("score", 0.0),
                    )
                )
            limited = vector_results[:limit]

            logger.info(
                f"Semantic search (user_id={user_id}, query_len={len(query)}) "
                f"returned {len(limited)} results"
            )

            return {
                "query": query,
                "total_results": len(limited),
                "results": [
                    _semantic_result(r, row_of(r), may_read_content) for r in limited
                ],
            }

        except KnowledgeBaseError as e:
            # Distinguished from the generic handler below so the response does
            # not read as "nothing matched". `total_results: 0` alongside a bare
            # "Search failed" is the same affirmative negative this campaign
            # closes on the agent path (#943) — a client rendering the count
            # shows "no results" for a search that never ran. The shape is
            # unchanged (no contract break); only the error text now says which
            # of the two happened.
            logger.error(f"Semantic search unavailable: {exception_log_name(e)}")
            return {
                "query": query,
                "total_results": 0,
                "results": [],
                "error": (
                    "Knowledge base search is unavailable — no documents were "
                    "searched. This is not a result of zero matches."
                ),
            }
        except Exception as e:
            logger.error(f"Semantic search failed: {exception_log_name(e)}")
            # Static `error` value — see list_documents (#866).
            return {
                "query": query,
                "total_results": 0,
                "results": [],
                "error": "Search failed",
            }

    async def fulltext_search_documents(
        self,
        query: str,
        document_type: Optional[str] = None,
        category: Optional[str] = None,
        tags: Optional[List[str]] = None,
        limit: int = 10,
        similarity_threshold: Optional[float] = None,
        rank_by: Optional[str] = None,
        user: Optional[Any] = None,
        team_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Full-text keyword search across document titles AND CONTENT (#1288).

        Backs ``POST /documents/search``. Matches exact tokens, not meaning —
        prefer :meth:`search_documents` for intent-based queries.

        Reads the same RBAC-isolated row set the inventory does
        (``list_for_inventory``: global ∪ own-org owned ∪ shared-to-my-teams,
        enforced in-query), rather than the inventory *DTO*. The DTO drops
        ``content`` and ``category``, which is why this endpoint could only
        ever score titles; going to the repository directly gains both with
        identical tenant isolation — same function, same arguments, no extra
        query. It deliberately does NOT use
        ``KnowledgeItemRepository.search_by_text``, whose ``enterprise_id``
        predicate carries no global arm and would therefore drop every
        platform-tier runbook (global rows hold no org — #770).

        Scoring is a weighted sum, normalised to 0..1 so it shares a scale with
        the ``similarity_threshold`` the API declares:

        * per field, the query scores 1.0 if it appears verbatim, else the
          fraction of its words present;
        * title is weighted above content, so a title hit outranks a body hit
          while a document matching both outranks either.

        **Non-matches are dropped.** This used to return the entire visible
        inventory, scoring a genuine body match 0.0 — identical to a document
        matching nothing at all — so real hits were crowded out by ``limit`` in
        creation order (#1288).

        Each score and excerpt, linear in its document, runs on a thread
        (#3116 B5b).

        Raises:
            KnowledgeQueryTooLong: ``query`` is longer than
                ``KB_QUERY_MAX_CHARS``, refused before anything runs.
        """
        from faultmaven.api.v1.utils.parsing import normalize_tags_field
        from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
        from faultmaven.modules.knowledge.domain.models.knowledge_item import (
            KnowledgeItemType,
        )
        from faultmaven.modules.knowledge.infrastructure.persistence.knowledge_item_repository import (  # noqa: E501
            DatabaseKnowledgeItemRepository,
        )

        if len(query) > KB_QUERY_MAX_CHARS:
            raise KnowledgeQueryTooLong(len(query), KB_QUERY_MAX_CHARS)

        try:
            enterprise_id = (
                getattr(user, "enterprise_id", None) or STANDALONE_ENTERPRISE_ID
            )
            user_id = getattr(user, "user_id", None) if user else None
            may_read_content = _may_read_document_content(user)

            item_type = None
            if document_type:
                try:
                    item_type = KnowledgeItemType(document_type)
                except ValueError:
                    # Unknown type → no matching items, as in list_documents.
                    logger.info(
                        f"Unknown document_type filter '{document_type}' — "
                        "no matching items"
                    )
                    return {"query": query, "total_results": 0, "results": []}

            async with self._db_session_factory() as session:
                repo = DatabaseKnowledgeItemRepository(session)
                items = await repo.list_for_inventory(
                    enterprise_id=enterprise_id,
                    user_id=user_id,
                    team_ids=team_ids,
                    item_type=item_type,
                )

            query_tokens = _tokenize(query)
            # Every score is 0 without tokens (a blank or punctuation-only
            # query), and a search that matches nothing returns nothing.
            if not query_tokens:
                return {"query": query, "total_results": 0, "results": []}

            # Filters are applied over the already tenant-isolated set,
            # mirroring list_documents, and before the scoring cap, so a small
            # category is scored as the vector route narrows to it.
            matching_items = [
                item
                for item in items
                if _row_matches(category, tags, item.category, list(item.tags or []))
            ]
            scored_results = []
            for item in matching_items[:_MAX_SCORED_DOCUMENTS]:
                score = await asyncio.to_thread(
                    _score_text_match,
                    query_tokens,
                    item.title or "",
                    item.content or "",
                )
                if score <= 0.0:
                    continue
                if similarity_threshold is not None and score < similarity_threshold:
                    continue

                scored_results.append((item, score))

            if rank_by == "priority":
                scored_results.sort(
                    key=lambda x: (
                        _priority_order((x[0].metadata or {}).get("priority")),
                        -x[1],
                    )
                )
            else:
                scored_results.sort(key=lambda x: x[1], reverse=True)

            limited_results = scored_results[:limit]

            logger.info(
                f"Full-text search (user_id={user_id}, query_len={len(query)}) "
                f"returned {len(limited_results)} results"
            )

            return {
                "query": query,
                "total_results": len(limited_results),
                "results": [
                    {
                        "document_id": item.item_id,
                        "content": (
                            await asyncio.to_thread(
                                _match_excerpt, query_tokens, item.content or ""
                            )
                            if may_read_content
                            else ""
                        ),
                        "metadata": {
                            "title": item.title or "Untitled",
                            "document_type": item.item_type.value,
                            "category": _reported_category(
                                item.category, item.item_type.value
                            ),
                            "tags": normalize_tags_field(
                                list(item.tags) if item.tags else []
                            ),
                            "priority": _reported_priority(
                                (item.metadata or {}).get("priority")
                            ),
                        },
                        "similarity_score": score,
                    }
                    for item, score in limited_results
                ],
            }

        except Exception as e:
            logger.error(f"Full-text search failed: {exception_log_name(e)}")
            # Static `error` value — see list_documents (#866).
            return {
                "query": query,
                "total_results": 0,
                "results": [],
                "error": "Search failed",
            }

    async def update_document_metadata(
        self, document_id: str, *, principal: str, **kwargs
    ) -> Optional[Dict[str, Any]]:
        """Update a published runbook's fields in knowledge_items.

        Loads the row (source of truth), applies title/content/tags/category/
        document_type/version updates, re-indexes ChromaDB when content
        changed, and only then persists the row. Returns the updated DTO, or
        ``None`` when the document is not found or its ingest never completed
        (#2394), before anything is embedded.

        A new ``content`` is stored as sent, line endings normalised, and is
        refused with ``RunbookQualityError`` (422) before anything is written
        when it holds a credential or a destructive command
        (:func:`enforce_runbook_security`, #2012). It is never rewritten. A
        new ``title`` is redacted (#1981). A ``content`` longer than the draft
        bound is refused with ``ValidationException`` (422), and one the
        indexing window cannot fit with ``IndexAdmissionRefused`` (413/503),
        both before anything is embedded or written (#2055). ``principal``, the
        user who asked, holds the check's slot (#2661).

        **A content change writes a new generation** (#2388, #952). The new
        content's chunks are written first, under a freshly minted
        ``vector_generation``, deleting nothing; then ONE targeted UPDATE
        writes the content and that generation together. The row and the
        chunks it serves therefore always describe the same text, whatever
        happens between the two stores:

        * the embed fails: nothing is written, the row and its chunks stay as
          they were;
        * the UPDATE fails: the row keeps its content and generation, so its
          old chunks are still the served ones, and the new chunks are
          superseded;
        * the UPDATE raises but landed: the row holds the new content and
          generation, and the new chunks are served;
        * two updates race: whichever UPDATE lands last leaves the content and
          the generation of the same call.

        Superseded chunks are never served. Once the UPDATE is known to have
        committed, the generation it replaced is deleted, best effort
        (:meth:`_delete_replaced_generation`, ruling (i) on #2388); a failed or
        in-doubt commit deletes nothing, and what is left (the new chunks of a
        failed update, the generation a racing update overwrote, a delete that
        failed) is the generation sweep's.

        The read and the write are deliberately SEPARATE sessions, rather than
        one transaction held open across the re-index (the other way to order
        this). ``get_by_id`` returns a detached domain object, so nothing
        between them needs a connection — and embedding takes a worker's BGE-M3
        load (about 20 s with its first batch, #2851) and then the encode,
        which is a long time to hold a pool slot idle in
        transaction (and, where a deployment sets
        ``idle_in_transaction_session_timeout``, long enough to have the
        connection killed out from under the commit).

        Splitting them would widen the read-modify-write window to cover the
        whole embed, so the row is RE-READ inside the write session, and the
        write is TARGETED (``repo.update_fields``): it sets only the fields
        this update changes and never ``is_published``, which is how a
        built-in runbook is retired. A full-row write would put back whatever
        it read for every other column, so an unpublish committing between
        the re-read and the write would be reverted (#1966). After the write
        commits the row is read once more, for the answer. A row deleted or
        unpublished while this update embedded keeps the vectors it wrote, and
        they are never served: no KB door admits a chunk whose row is gone or
        unpublished (#2397). They are never discarded here.

        Residual: if ``add_documents`` writes part of the new chunks and then
        raises, the update fails with the row unchanged; the partial chunks
        are superseded.
        """
        try:
            from faultmaven.infrastructure.persistence.models import (
                KnowledgeItemModel,
            )
            from faultmaven.modules.knowledge.domain.models.knowledge_item import (
                KnowledgeItemType,
            )
            from faultmaven.modules.knowledge.infrastructure.persistence.knowledge_item_repository import (  # noqa: E501
                DatabaseKnowledgeItemRepository,
            )

            content_changed = bool(kwargs.get("content"))

            # Read in its own session, which then CLOSES. `get_by_id` returns a
            # detached domain object (`_to_domain`), so nothing below needs the
            # connection — and holding one across the embed would leave a
            # PostgreSQL transaction idle for the whole cold-load window,
            # burning a pool slot and inviting
            # `idle_in_transaction_session_timeout` to kill the very connection
            # the commit still needs.
            async with self._db_session_factory() as session:
                item = await DatabaseKnowledgeItemRepository(session).get_by_id(
                    document_id
                )

            if item is None:
                logger.warning(f"Document {document_id} not found for update")
                return None
            if not item.ingest_complete:
                # ``ingest_complete`` is false (#2394): refused before anything
                # is embedded.
                logger.warning(
                    f"Document {document_id} is an incomplete ingest; not updated"
                )
                return None

            # Gated on a wired vector store as well as on the content change:
            # with no store there is nothing to index, and building the index
            # model anyway would make a deployment that never indexes start
            # dereferencing `item.scope` / `item.item_type` on a path that used
            # to skip them entirely.
            needs_reindex = content_changed and bool(self._vector_store)

            # Apply the requested changes ONCE, as data. The same values are
            # applied twice — to the snapshot, to build what gets embedded, and
            # to a freshly re-read row at commit time. Computing them once is
            # what keeps those two from drifting.
            updates = {}
            if kwargs.get("content"):
                # Normalised here too (#1403). This is the ONLY write path that
                # reaches ChromaDB with caller-supplied content and NO runbook
                # quality gate: ``PUT /knowledge/documents/{id}`` is
                # ``require_authentication`` with an untyped ``dict`` body, so
                # there is no request model to normalise on, and a ``content``
                # key here sets ``needs_reindex`` and re-chunks the document
                # below. Under CRLF that put ``\r`` into the embedded text and
                # moved the chunk boundaries — measured across the shipped
                # corpus as 16 extra chunks and 1284 of 1297 chunks carrying a
                # ``\r``.
                content = normalize_line_endings(kwargs["content"])
                # The draft bound, as upload holds it (#1950, #2055): 422
                # before any embed. Only the 10 MB body cap applied here.
                ensure_draft_content_within_bound(content)
                # The security half of the gate, before the first write
                # (#2012): a body holding a credential is refused (422), and
                # the body is otherwise stored as the author wrote it. It used
                # to be run through the sanitizer instead, which rewrote 20 of
                # the 91 shipped bodies — IP addresses, and commands cut
                # (``get-login-password <PASSWORD_…> "$REGION"``) — on every
                # edit, and redacted nothing on create.
                await aenforce_runbook_security(content, principal=principal)
                updates["content"] = content
            if kwargs.get("title"):
                require_title_fits(kwargs["title"], KnowledgeItemModel.title)
                updates["title"] = await sanitize_item_title(
                    self._sanitizer, kwargs["title"], KnowledgeItemModel.title
                )
            if "tags" in kwargs:
                updates["tags"] = [str(t) for t in (kwargs["tags"] or [])]
            if kwargs.get("category"):
                updates["category"] = kwargs["category"]
            if kwargs.get("document_type"):
                try:
                    updates["item_type"] = KnowledgeItemType(kwargs["document_type"])
                except ValueError:
                    logger.info(
                        f"Ignoring unknown document_type "
                        f"'{kwargs['document_type']}' on update"
                    )

            def _apply(target) -> None:
                for field, value in updates.items():
                    setattr(target, field, value)
                if "version" in kwargs:
                    meta = dict(target.metadata or {})
                    meta["version"] = kwargs["version"]
                    target.metadata = meta

            _apply(item)

            # Index the new content BEFORE the row is written, under the
            # generation the UPDATE below writes with it (#2388): an
            # unavailable or hung embedder raises here having written to
            # neither store (#945, #952).
            #
            # The chunk metadata is stamped with this timestamp so it does not
            # carry the PREVIOUS one. The row's own `updated_at` is set by
            # the row write at commit time and will be LATER than this by
            # however long the embed takes — seconds, or a cold load's minutes.
            # Nothing compares the two; retrieval reads the chunk value only as
            # a recency signal.
            if needs_reindex:
                from faultmaven.modules.knowledge.domain.models.knowledge_item import (  # noqa: E501
                    mint_vector_generation,
                )

                item.updated_at = datetime.now(timezone.utc)
                updates["vector_generation"] = mint_vector_generation()
                # Admitted to the indexing slot first (#2055): a 413 or 503
                # refusal has written nothing, so the row and its vectors are
                # unchanged.
                async with await self._index_ticket(
                    self._chunks(item.content), principal=principal
                ) as ticket:
                    await self._index_document_in_vector_store(
                        self._build_index_model(item),
                        enterprise_id=item.enterprise_id,
                        generation=updates["vector_generation"],
                        ticket=ticket,
                    )

            switched_from: Optional[str] = None
            async with self._db_session_factory() as session:
                repo = DatabaseKnowledgeItemRepository(session)

                # RE-READ before writing: it tells a document deleted while
                # we embedded from one that is still there.
                current = await repo.get_by_id(document_id)
                if current is None:
                    # Deleted while we embedded: no door admits the
                    # vectors we wrote (#2397).
                    logger.warning(
                        f"Document {document_id} was deleted during its "
                        "update; the update was abandoned"
                    )
                    return None

                # A TARGETED write of only the fields this update changes
                # (#1966). A full-row write from the re-read would put back
                # whatever it read for every other column — and one of
                # those, `is_published`, is how a built-in runbook is
                # retired: an unpublish committing between our re-read and
                # our write would be reverted, and the runbook republished
                # with the vectors written above. The targeted UPDATE waits
                # for such a writer (its row lock on PostgreSQL, the writer
                # lock on SQLite) and leaves its `is_published` alone.
                # (The metadata blob is still read-modify-written when a
                # `version` is given; the only other metadata writer is the
                # pack bootstrap's hash stamp.)
                fields = dict(updates)
                if "version" in kwargs:
                    meta = dict(current.metadata or {})
                    meta["version"] = kwargs["version"]
                    fields["metadata"] = meta
                if fields and not await repo.update_fields(document_id, fields):
                    # Deleted between the re-read and the write.
                    logger.warning(
                        f"Document {document_id} was deleted during its "
                        "update; the update was abandoned"
                    )
                    return None
                # The UPDATE committed: the generation the row carried before
                # it is never served again (ruling (i) on #2388).
                if "vector_generation" in fields:
                    switched_from = current.vector_generation

                # The row AS COMMITTED, after our write, for the answer.
                # If it was unpublished meanwhile, the vectors this update
                # wrote are never served (#2397).
                committed = await repo.get_by_id(document_id)
                if committed is None:
                    # Deleted after our write committed.
                    _apply(current)
                    committed = current

            if switched_from:
                await self._delete_replaced_generation(document_id, switched_from)
            logger.info(f"Successfully updated document {document_id}")

            # Built from the COMMITTED row, not the pre-embed snapshot: the
            # snapshot's `updated_at` predates the edit, and any field another
            # writer changed during the embed would be reported as the value we
            # tried to write rather than the one that is stored.
            return {
                "document_id": committed.item_id,
                "title": committed.title,
                "content": committed.content,
                "document_type": committed.item_type.value,
                "category": committed.category or "",
                "tags": list(committed.tags) if committed.tags else [],
                "updated_at": (
                    committed.updated_at.isoformat() if committed.updated_at else ""
                ),
            }

        except (
            RunbookQualityError,
            ValidationException,
            IndexAdmissionRefused,
            GateUnavailable,
        ):
            # A refused body (422, the draft bound's included) or a document
            # the indexing window refused (413/503): client-side outcomes, not
            # faults, so re-raised without the ERROR line, as
            # ``upload_document`` does.
            raise
        except Exception as e:
            logger.error(
                f"Failed to update document {document_id}: {exception_log_name(e)}"
            )
            raise

    async def bulk_update_documents(
        self, document_ids: List[str], updates: Dict[str, Any], *, principal: str
    ) -> Dict[str, Any]:
        """Bulk update document metadata. An ``updates`` naming ``content`` is
        refused with ``ValidationException`` (422) before any document is
        touched.

        ``errors`` is returned verbatim to the caller in a 200 body by
        ``POST /knowledge/documents/bulk-update``, which any authenticated
        caller may reach (#866), so per-target entries never carry exception
        text — the log line names the class.
        """
        if "content" in updates:
            # Metadata only (#2055): content re-indexes, one document per
            # request, through its own window.
            raise ValidationException(
                "Bulk update changes metadata only. Change a document's content "
                "with PUT /knowledge/documents/{id}."
            )
        updated_count = 0
        errors = []

        for doc_id in document_ids:
            try:
                fields = {k: v for k, v in updates.items() if k != "principal"}
                result = await self.update_document_metadata(
                    doc_id, principal=principal, **fields
                )
                if result:  # If not None (document found and updated)
                    updated_count += 1
                else:
                    errors.append(f"Document {doc_id} not found")
            except Exception as e:
                errors.append(f"Document {doc_id}: update failed")
                logger.error(
                    f"Failed to update document {doc_id}: {exception_log_name(e)}"
                )

        logger.info(
            f"Bulk update completed: {updated_count}/{len(document_ids)} documents updated"
        )

        return {
            "success": True,
            "updated_count": updated_count,
            "total_requested": len(document_ids),
            "errors": errors if errors else [],
        }

    async def bulk_delete_documents(self, document_ids: List[str]) -> Dict[str, Any]:
        """Bulk delete documents.

        ``errors`` is returned verbatim to the caller in a 200 body (see
        ``bulk_update_documents``), so neither the raised exception nor the
        per-document ``error`` field — both of which carry driver text — is
        echoed; the log line names the class. Each entry is the
        constant "delete failed" per id. A document counted as deleted has no
        chunk retrievable through a KB door: :meth:`delete_document` reports
        success once its row change commits, and a vector delete that fails
        after it is not a failed delete (#2397). A document whose LLM traces
        cannot be purged is a failed delete, left as it was (#2575). Each
        conversion is erased once for the whole batch. After the first refusal
        a document whose conversion is not yet erased fails without another
        call to the trace backend; one with nothing left to erase is deleted.
        """
        deleted_count = 0
        errors = []
        purge = TracePurge(self._trace_eraser)

        for doc_id in document_ids:
            try:
                result = await self._delete_document(doc_id, purge)
                if result.get("success"):
                    deleted_count += 1
                else:
                    errors.append(f"Document {doc_id}: delete failed")
                    logger.error(
                        f"Failed to delete document {doc_id}: "
                        f"{result.get('error', 'Unknown error')}"
                    )
            except Exception as e:
                errors.append(f"Document {doc_id}: delete failed")
                logger.error(
                    f"Failed to delete document {doc_id}: {exception_log_name(e)}"
                )

        logger.info(
            f"Bulk delete completed: {deleted_count}/{len(document_ids)} documents deleted"
        )

        return {
            "success": True,
            "deleted_count": deleted_count,
            "total_requested": len(document_ids),
            "errors": errors if errors else [],
        }

    async def get_knowledge_stats(self) -> Dict[str, Any]:
        """Get knowledge base statistics - API compatible method"""
        base_stats = await self.get_document_statistics()

        return {
            "total_documents": base_stats.get("total_documents", 0),
            "document_types": base_stats.get("documents_by_type", {}),
            "categories": {},  # Would be populated from real data
            "total_chunks": 0,  # Would be calculated from chunked documents
            "avg_chunk_size": 0,  # Would be calculated
            "storage_used": "0 MB",  # Would be calculated
            "last_updated": base_stats.get("last_updated"),
        }

    async def get_search_analytics(self) -> Dict[str, Any]:
        """Get search analytics"""
        return {
            "popular_queries": [],
            "search_volume": 0,
            "avg_response_time": 0.0,
            "hit_rate": 0.0,
            "category_distribution": {},
            "enhanced_metrics": {},
        }


# Phase 4 Complete: Adapter classes have been removed as core components now implement interfaces directly
