"""
Knowledge Base Vector Store

ChromaDB adapter for the unified KB collection (faultmaven_kb).
All scopes (global, team, personal) share one collection with metadata-based
scope filtering. This is distinct from CaseVectorStore, which prefixes "case_"
and is designed for ephemeral per-case evidence collections.

Filter-presence check: a query against faultmaven_kb MUST name at least one
scope key in its `where` clause or it is rejected with ValueError. That is a
presence check and not a tenant check — see `_require_kb_filter_present`. The
tenant control is `build_kb_scope_filter`, which conjuncts the `enterprise_id`
stamp (#1168, refused on write in `add_documents` when absent) onto every arm
of the read scope (#1775). A chunk written before #1168 carries no stamp, and
no `vector_generation` either (that predates revision 022, #2388), so admission
never served it: restamping it (#1777) changes nothing for reads. Its row is
served again by the bootstrap repair or the pack re-ingest, which write fresh
chunks with both.

Hybrid search: Two-stage retrieval + reranking pipeline:
  Stage 1 — Recall: Casts a wide net with two sequential retrieval arms that
  share ONE query embedding (the vector is the same for every arm and probe):
    a) Pure vector search (semantic similarity)
    b) Keyword-constrained vector search (exact identifier matches), one
       ChromaDB query per keyword, up to 3
  Stage 2 — Rerank: Scores candidates using multiple signals:
    - Term overlap, IDF-weighted (how much of the query's DISCRIMINATING
      vocabulary appears in the chunk — see :class:`CorpusTermStats`)
    - Metadata match (domain/service alignment with query context)
    - Status signal (lifecycle: verified > in-review > draft > stale > deprecated)
    - Staleness penalty (older content scores lower)
    - Scope preference (personal > team > global tiebreaking)

Two scores, deliberately different, both returned (#1272):
  ``score``         the raw cosine similarity from ChromaDB. ABSOLUTE and
                    comparable across queries, so it is the scale every
                    admission floor is calibrated in.
  ``rerank_score``  the Stage-2 blend that DETERMINED THE ORDER. Relative to
                    this candidate set only; comparing it across queries is
                    meaningless. It used to be computed, sorted on, and then
                    thrown away, so the ordering of a hybrid result could not
                    be explained from the results themselves.
Never filter on ``rerank_score`` and never rank on ``score`` alone.
"""

import asyncio
import logging
import math
import re
import threading
import unicodedata
import uuid
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from chromadb.errors import NotFoundError

from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
from faultmaven.infrastructure.base_client import BaseExternalClient
from faultmaven.infrastructure.chroma_client import blocking_executor_for
from faultmaven.infrastructure.embedding_guard import embed_query_or_raise
from faultmaven.infrastructure.knowledge.admission import admitted_hits, read_deepening
from faultmaven.infrastructure.vector_similarity import (
    cosine_from_chroma_distance,
)
from faultmaven.models.exceptions import KnowledgeBaseError, KnowledgeQueryTooLong
from faultmaven.models.interfaces import (
    KB_QUERY_MAX_CHARS,
    AdmitParents,
    IKnowledgeVectorStore,
    require_admit,
)
from faultmaven.models.vector_metadata import VectorMetadata
from faultmaven.modules.knowledge.taxonomy import RunbookStatus
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.text_fold import fold_text

logger = logging.getLogger(__name__)

# Minimum keyword length for extraction
MIN_KEYWORD_LENGTH = 3

# A query term occurring in at most this FRACTION of indexed chunks counts as
# identifier-like. Rarity, not spelling: the shape patterns below catch
# CamelCase and numeric codes but miss the lowercase technical nouns that carry
# the most information in this domain (`qemu`, `enospc`, `libvirt`), while
# happily matching ordinary prose. Expressed as a ratio rather than an IDF
# value so it does not silently re-tune itself as the corpus grows. Measured on
# the shipped pack (1297 chunks): 2% ≈ 25 chunks, which admits `enospc`
# (11 chunks), `binary` (23) and every unseen term, and excludes `pid` (84).
IDENTIFIER_DF_RATIO = 0.02

# Upper bound on the corpus the term index is built over. Beyond it the index
# is skipped and every consumer falls back to its pre-IDF behaviour — degraded
# ranking is survivable, a multi-minute blocking scan on the KB read path is
# not.
MAX_TERM_INDEX_CHUNKS = 50_000

# Patterns that indicate identifier-like tokens — these benefit most from
# exact keyword matching because embeddings often miss them. Kept as the
# FALLBACK for when no term index is available; ``IDENTIFIER_DF_RATIO`` is the
# primary test wherever corpus statistics exist. Read only as a yes/no. The
# lookbehinds start a search only at the start of a run of the leading class,
# which keeps the code, service and dotted patterns linear (#2721) and gives the
# same yes/no: a match inside a run also matches from the run's start.
IDENTIFIER_PATTERNS = [
    re.compile(r"(?<![A-Z])[A-Z]{2,}[-_]\d+"),  # Error codes: ERR-500, SQLSTATE-42000
    re.compile(r"\d{3,}"),  # Status codes: 503, 404
    re.compile(r"(?<![a-z])[a-z]+-[a-z]+-[a-z]+"),  # Service names: payment-gateway-svc
    re.compile(r"[A-Z][a-z]+[A-Z]"),  # CamelCase: CrashLoopBackOff
    re.compile(r"/[a-z/_-]+"),  # File paths: /var/log/syslog
    re.compile(r"(?<!\w)\w+\.\w+\.\w+"),  # Dotted names: java.lang.OutOfMemoryError
]

# Scope tier ordering for tiebreaking (lower = higher priority)
SCOPE_PRIORITY = {"personal": 0, "team": 1, "global": 2}

# Reranker weights — how much each signal contributes to final score
# Default reranker weights (natural language queries)
RERANK_WEIGHT_VECTOR = 0.40
RERANK_WEIGHT_TERM_OVERLAP = 0.25
RERANK_WEIGHT_METADATA = 0.20
RERANK_WEIGHT_FRESHNESS = 0.15

# Shifted weights for identifier-heavy queries (error codes, service names)
RERANK_WEIGHT_VECTOR_ID = 0.25
RERANK_WEIGHT_TERM_OVERLAP_ID = 0.40
RERANK_WEIGHT_METADATA_ID = 0.20
RERANK_WEIGHT_FRESHNESS_ID = 0.15

# Staleness decay: score = 1 / (1 + days/HALF_LIFE)
STALENESS_HALF_LIFE_DAYS = 365

#: Lifecycle trust per frontmatter ``status``, one entry per ``RunbookStatus``
#: member (a test pins the coverage, so a new lifecycle state cannot score as
#: an unknown string by omission). Keyed by the enum; a chunk's plain-string
#: status finds its entry because a ``str`` enum hashes and compares as its
#: value.
_STATUS_WEIGHTS: Dict[RunbookStatus, float] = {
    RunbookStatus.DRAFT: -0.1,
    RunbookStatus.IN_REVIEW: 0.1,
    RunbookStatus.VERIFIED: 0.4,
    RunbookStatus.STALE: -0.2,
    RunbookStatus.DEPRECATED: -0.3,
}

# Most negative sum ``_compute_metadata_score`` can reach (deprecated, no
# domain/service match). The signal is mapped from [this, 1.0] onto [0, 1]
# instead of being truncated at zero, so demotion survives.
_METADATA_SCORE_MIN = min(_STATUS_WEIGHTS.values())

# Collection name that requires scope filtering
KB_COLLECTION = "faultmaven_kb"

# The collection-metadata key every write moves to a fresh random value, so a
# write made through any store, in any process, changes the term index's
# signature even when it leaves the size unchanged (#2064).
KB_WRITE_TOKEN_KEY = "fm_kb_write_token"

# The one tier whose CONTENT any principal may read. Platform-curated, and
# readable by every tenant by construction (migration 033's per-command RLS
# policies). Used to scope the term-index build — the store's only content read
# — so that corpus statistics are never derived from another tenant's runbooks:
# global chunks stamped with the platform enterprise, the value `kb_seed` and
# the single-tenant writers stamp (#1775), the same form `build_kb_scope_filter`
# returns for a caller with no usable enterprise.
_GLOBAL_TIER = {
    "$and": [{"scope": "global"}, {"enterprise_id": STANDALONE_ENTERPRISE_ID}]
}

# The keys `_require_kb_filter_present` looks for: a KB `where` clause naming
# none of them is refused. Membership means a key CAN carry scope, never that a
# clause using one is scoped — the check is presence only.
# `build_kb_scope_filter` draws its arms from three of these
# (`scope`/`owner_id`/`parent_document_id`), and
# `test_the_guards_key_set_is_the_read_filters_key_set` pins this set as a
# superset of the read filter's. Team visibility is no longer a metadata key —
# it is resolved to an id allowlist (parent_document_id ∈ {...}) from the share
# table (ADR-013 §D4). There is deliberately no `organization_id`: no chunk ever
# carried it, `VectorMetadata` no longer declares it (a write naming it is
# refused), and ADR-017 makes it billing attribution, never a visibility
# predicate — so a clause keyed on it alone named a "scope" that matched
# nothing, and is now refused as unscoped (#1168). Nor is `enterprise_id` here,
# deliberately: `build_kb_scope_filter` conjuncts it INSIDE each arm (#1775),
# and a clause keyed on it alone would read every personal runbook in the
# tenant — it must stay refused as unscoped.
SCOPE_FILTER_KEYS = {"scope", "owner_id", "parent_document_id"}

# Common English stop words for term overlap scoring
_STOP_WORDS = frozenset(
    {
        "the",
        "is",
        "at",
        "which",
        "on",
        "a",
        "an",
        "and",
        "or",
        "but",
        "in",
        "with",
        "to",
        "for",
        "of",
        "not",
        "no",
        "can",
        "how",
        "what",
        "why",
        "when",
        "where",
        "do",
        "does",
        "did",
        "are",
        "was",
        "were",
        "has",
        "have",
        "had",
        "be",
        "been",
        "being",
        "this",
        "that",
        "from",
        "by",
        "it",
        "its",
        "my",
        "our",
        "your",
        "their",
    }
)


def _flatten_filter_keys(where: dict) -> set:
    """Extract all filter keys from a ChromaDB where clause, including nested $or/$and."""
    keys = set()
    for k, v in where.items():
        if k in ("$or", "$and") and isinstance(v, list):
            for clause in v:
                if isinstance(clause, dict):
                    keys.update(_flatten_filter_keys(clause))
        else:
            keys.add(k)
    return keys


# Token separators. Includes the markdown/code punctuation the KB is written in
# (backticks, pipes, slashes, `=`, `+`, `*`, `#`): without them ``df`` inside
# "`df -h`" tokenizes as "`df" and never matches the query term ``df``, and
# every path component in `/var/log/syslog` is lost inside one token. The
# corpus is markdown, so this is not an edge case — it is most of the corpus.
_TOKEN_SEPARATORS = re.compile(r"[\s,;:!?.()\[\]{}<>\"'`|/\\=+*#]+")


def _tokenize(text: str) -> List[str]:
    """Split text into folded (``fold_text``) tokens, stripping punctuation."""
    return [t for t in _TOKEN_SEPARATORS.split(fold_text(text)) if t and len(t) >= 2]


def _group_chunk_ids_by_parent(chunk_ids: Iterable[Any]) -> Dict[str, List[str]]:
    """Group chunk ids by the parent their id names: the part before its last
    ``_chunk_`` (``{item_id}_chunk_{N}_{generation}``, #2388)."""
    by_parent: Dict[str, List[str]] = {}
    for chunk_id in chunk_ids:
        if isinstance(chunk_id, str):
            by_parent.setdefault(chunk_id.rsplit("_chunk_", 1)[0], []).append(chunk_id)
    return by_parent


class CorpusTermStats:
    """Document frequencies over one collection — the IDF the reranker lacked.

    ``_compute_term_overlap`` used to weigh every query term the same, so on the
    shipped pack ``pid`` (84 of 1297 chunks) counted exactly as much as
    ``enospc`` (11). That is the mechanism behind #1272: a query is scored on
    how many of its words appear rather than on whether the words that
    *identify the problem* appear, and in a corpus of operational prose the
    generic words appear everywhere.

    A minimal inverted index — term → the rows containing it — built once per
    collection and reused. Only document frequency is read out of it, so a
    plain ``Counter`` would do; postings are kept because they cost the same to
    build and leave the door open to per-chunk questions without a second scan.

    Cheap to be wrong about: every consumer treats ``None`` as "no statistics"
    and falls back to its pre-IDF behaviour. A failed build degrades ranking;
    it never fails a search.
    """

    __slots__ = ("n_chunks", "_postings", "_signature")

    def __init__(self, documents: List[str], signature: Any = None) -> None:
        self.n_chunks = len(documents)
        self._signature = signature
        postings: Dict[str, Set[int]] = {}
        for row, doc in enumerate(documents):
            for term in set(_tokenize(doc or "")):
                postings.setdefault(term, set()).add(row)
        self._postings = postings

    @property
    def signature(self) -> Any:
        """Value the cache compares to decide whether this index is still current."""
        return self._signature

    def document_frequency(self, term: str) -> int:
        """How many chunks contain ``term``."""
        return len(self._postings.get(term, ()))

    def idf(self, term: str) -> float:
        """Smoothed inverse document frequency, always >= 1.0.

        ``log((N+1)/(df+1)) + 1``. The +1s keep an unseen term finite and keep
        every weight positive, so a term can never subtract from an overlap.
        """
        return math.log((self.n_chunks + 1) / (self.document_frequency(term) + 1)) + 1.0

    def is_identifier(self, term: str) -> bool:
        """Is this term rare enough in THIS corpus to behave like an identifier?"""
        return self.document_frequency(term) <= IDENTIFIER_DF_RATIO * self.n_chunks


class _WriteMarker:
    """One write call's duty to move the write token, across every attempt (#2064).

    ``call_external`` may run a write wrapper more than once. An attempt whose
    write lands and whose response is lost raises, and its marker can fail on
    the same broken transport; the retry then finds nothing left to write and
    returns success. So the marker belongs to the call: an attempt calls
    :meth:`reached` before its write call, and every attempt, one that found
    nothing to write included, ends in :meth:`settle` (:meth:`attempts`).
    While a write was reached and the token has not moved since, ``settle``
    moves it. Later attempts leave it unless they reach a write again, as a
    retried ``add_documents`` always does (it cannot know its write landed).
    Attempts run one after another, never together.
    """

    __slots__ = ("_store", "_collection_name", "_pending")

    def __init__(self, store: "KnowledgeVectorStore", collection_name: str) -> None:
        self._store = store
        self._collection_name = collection_name
        # The collection a write was reached on, until its token moves.
        self._pending: Any = None

    def reached(self, collection: Any) -> None:
        self._pending = collection

    def settle(self) -> None:
        if self._pending is not None and self._store._mark_written(
            self._pending, self._collection_name
        ):
            self._pending = None

    def attempts(self, wrapper: Callable[[], Any]) -> Callable[[], Any]:
        """``wrapper`` with :meth:`settle` in its ``finally``."""

        def _attempt() -> Any:
            try:
                return wrapper()
            finally:
                self.settle()

        return _attempt


class KnowledgeVectorStore(BaseExternalClient, IKnowledgeVectorStore):
    """Vector store for the unified KB collection (faultmaven_kb).

    All KB scopes (global, team, personal) share one ChromaDB collection.
    Which rows a caller may read is decided by the metadata filter it passes.

    **Filter-presence check:** a query against faultmaven_kb MUST name one of
    ``SCOPE_FILTER_KEYS`` in its `where` clause — see
    :meth:`_require_kb_filter_present`, which checks that a filter is *present*
    and not that it is *scoped*. It is not the tenant control; the tenant
    control is ``build_kb_scope_filter``, which conjuncts the ``enterprise_id``
    stamp every KB write the service makes carries (#1168) onto each arm of
    the read scope (#1775).

    Case evidence collections (case_{case_id}) are exempt from the check
    since they are already scoped by case ownership.
    """

    def __init__(self, client):
        """Initialize knowledge vector store.

        Args:
            client: ChromaDB client instance (PersistentClient or HttpClient).
        """
        super().__init__(
            client_name="knowledge_vector_store",
            service_name="KnowledgeVectorStore",
            enable_circuit_breaker=True,
            circuit_breaker_threshold=5,
            circuit_breaker_timeout=60,
        )

        self.client = client
        # On the HttpClient arm every ChromaDB call runs in the chroma-http
        # executor, so a slow server never holds the event loop (#2056). A local
        # PersistentClient's calls stay on the loop thread as before, local work
        # outside #2056's scope. An HTTP client built outside the door is
        # refused here.
        self.blocking_executor = blocking_executor_for(client)
        # Per-collection term index, rebuilt when the collection's size or its
        # write token changes (#2064).
        # Never a correctness dependency: a miss degrades ranking to the
        # pre-IDF blend, it does not fail a search.
        self._term_stats: Dict[str, CorpusTermStats] = {}
        # Bumped by every invalidation. A build stores its index only if the
        # generation it started under is still current, so a write that lands
        # while a build reads the documents never leaves that build's index
        # behind. On the HTTP arm builds run in a worker thread, concurrently
        # with writes (#2056).
        self._term_stats_generation: Dict[str, int] = {}
        # Makes "is the generation still current, then store" one step against
        # an invalidation on the loop thread.
        self._term_stats_lock = threading.Lock()
        # One index lookup in flight per collection. A concurrent caller awaits
        # it rather than start a build of its own.
        self._term_stats_inflight: Dict[str, "asyncio.Future[Any]"] = {}
        self.logger.info("KnowledgeVectorStore initialized (permanent KB collections)")

    def _invalidate_term_stats(self, collection_name: str) -> None:
        """Drop the cached term index for a collection, and bump its generation.

        Called before AND after every write that adds or deletes chunks. The
        signature (size, write token) sees a write made through any store once
        :meth:`_mark_written` has moved the token, which the write call keeps
        trying across its attempts (:class:`_WriteMarker`); the generation
        covers this store's own writes from the moment they land, and a build
        that races one in this process. Before, from the caller: a cached
        index is never read across the write. After, in the write wrapper's
        own ``finally``, on the thread that made the write: a build that
        started after the first call but read the documents before the write
        landed finishes under an old generation, so its index is not stored,
        or is dropped if it already was. The after call runs once the write
        has landed, even when the caller's await was cancelled first.
        """
        with self._term_stats_lock:
            self._term_stats_generation[collection_name] = (
                self._term_stats_generation.get(collection_name, 0) + 1
            )
            self._term_stats.pop(collection_name, None)

    def _mark_written(self, collection: Any, collection_name: str) -> bool:
        """Move the collection's write token, so every store sees this write (#2064).

        Returns whether the token moved. Reached through :class:`_WriteMarker`
        at the end of every attempt of a write call once a write was reached,
        until it succeeds: whether the attempt's write returned or raised
        part-way, and in a retry that found the write already landed. The
        metadata is read fresh from the client and the token merged in:
        ``modify`` replaces the whole dict, and a ``Collection`` fetched
        earlier holds stale metadata. Precondition: the collection declares no
        ``hnsw:space`` key, the one key ``modify`` refuses to change (none
        does; see ``vector_similarity``).

        Ordering: the token moves AFTER the write lands, and a lookup reads it
        BEFORE it reads the documents. The next lookup that STARTS a build
        after the token moved rebuilds, and a build that read a write's
        documents under the token from before that write is replaced then. A
        search that joins a build already in flight from before the write may
        be served that build's index once; the next lookup does not reuse it.
        A random token, not a counter: two writers incrementing one counter
        could both write the same value.

        Never raises: ranking is not a correctness dependency, so a failed
        marker write is logged and the write's own outcome stands. Residual: a
        marker that fails in every attempt of its call, a process killed
        between its write and its marker, a writer running an image without
        this, or a writer that bypasses this store (an external tool writing
        the collection directly) leaves other stores on their index until the
        size or the token next changes.
        """
        try:
            current = self.client.get_collection(name=collection_name).metadata
            merged = dict(current or {})
            merged[KB_WRITE_TOKEN_KEY] = uuid.uuid4().hex
            collection.modify(metadata=merged)
            return True
        except Exception as e:  # noqa: BLE001
            self.logger.warning(
                f"KB write token not moved for '{collection_name}': {exception_log_name(e)} — other "
                f"stores keep their term index until the collection next changes"
            )
            return False

    async def _term_stats_for(self, collection_name: str) -> Optional[CorpusTermStats]:
        """The term index for a collection, with one lookup in flight at a time.

        Runs :meth:`_corpus_term_stats` through ``run_blocking``. On the
        ``HttpClient`` arm that is the chroma-http executor, off the event loop
        (#2056). A caller that arrives while a lookup for the same collection is
        in flight awaits that lookup. Without this, concurrent cache misses
        would each read and tokenize the whole global tier in parallel workers.
        """
        inflight = self._term_stats_inflight.get(collection_name)
        if inflight is None:
            inflight = asyncio.ensure_future(
                self.run_blocking(self._corpus_term_stats, collection_name)
            )
            self._term_stats_inflight[collection_name] = inflight

            def _done(future: "asyncio.Future[Any]") -> None:
                if self._term_stats_inflight.get(collection_name) is future:
                    del self._term_stats_inflight[collection_name]

            inflight.add_done_callback(_done)
        # Shielded: a caller cancelled mid-wait (a dropped request) must not
        # cancel the lookup the other callers are waiting on.
        return await asyncio.shield(inflight)

    def _corpus_term_stats(self, collection_name: str) -> Optional[CorpusTermStats]:
        """Term index for a collection, built once and reused.

        **Built over the platform tier only — global chunks stamped with the
        platform enterprise (``_GLOBAL_TIER``, #1775) — and that is a
        tenant-isolation property, not a convenience.** This is the one read in the store that
        needs chunk TEXT rather than ids, and an unscoped content read of
        ``faultmaven_kb`` would pull every tenant's personal and team runbooks
        into one process-wide index — the exact shape
        ``tests/integration/security/test_kb_tenant_isolation_probe.py`` exists
        to refuse. Platform-stamped global chunks are platform-curated and
        readable by every tenant by construction (migration 033), so their
        document frequencies cross no boundary; a global chunk stamped with a
        tenant is left out. The cost is that a tenant's own runbooks do not
        influence the IDF weights; that is the right trade, and on the shipped
        corpus the global tier IS the corpus.

        Synchronous and blocking, so it is reached through
        :meth:`_term_stats_for`. That runs it through ``run_blocking``, so on
        the ``HttpClient`` arm its ChromaDB reads and the tokenizing of the
        whole global tier happen in the chroma-http executor, off the event
        loop (#2056), with one lookup per collection in flight. The cached
        index is keyed on (size, write token), the token read from the
        collection object this lookup fetches, before the documents (see
        :meth:`_mark_written`). A write through this store that lands while
        it reads bumps the collection's generation (see
        :meth:`_invalidate_term_stats`), and the index it then built is
        returned to its callers but not stored. Deliberately OUTSIDE
        ``call_external``, beside the query embedding, for the same reason it
        is: a failure here is
        a deterministic local fault, not a ChromaDB one, and raising it inside
        the wrapper would burn the retry budget and charge the circuit breaker
        this store shares with the KB read path. It does not raise at all: every
        failure returns ``None`` and every caller handles it — including a
        collection whose ``count()`` is not a number, which is why the size
        comparison lives inside the guarded block rather than after it. Bounded
        by ``MAX_TERM_INDEX_CHUNKS``.
        """
        # Read before the collection is: an invalidation from here on means
        # the documents this build reads may predate a write.
        generation = self._term_stats_generation.get(collection_name, 0)
        try:
            collection = self._get_or_create_collection(collection_name)
            size = int(collection.count())
            # getattr, not .metadata: a real Collection always has it, and a
            # test double without it must still get an index (size alone).
            token = (getattr(collection, "metadata", None) or {}).get(
                KB_WRITE_TOKEN_KEY
            )
            signature = (size, token)

            cached = self._term_stats.get(collection_name)
            if cached is not None and cached.signature == signature:
                return cached

            if size > MAX_TERM_INDEX_CHUNKS:
                self.logger.warning(
                    f"KB term index skipped: collection '{collection_name}' holds "
                    f"{size} chunks, over the {MAX_TERM_INDEX_CHUNKS} cap — "
                    f"reranking falls back to unweighted term overlap"
                )
                return None

            # Signature is the WHOLE collection's (size, write token), while the
            # documents read are the platform-stamped global ones: coarser than
            # the thing it guards, so a change in another tier also invalidates
            # it. Every write through any store moves the token, so a same-size
            # write by another replica or process is seen too, by the next
            # lookup that starts a build (#2064; residuals: _mark_written). A
            # collection with no token yet (None) is guarded by its size alone
            # until its first write.
            payload = collection.get(where=_GLOBAL_TIER, include=["documents"])
            documents = payload.get("documents") or []
            stats = CorpusTermStats(documents=documents, signature=signature)
            if stats.n_chunks == 0:
                # An EMPTY global tier is not a corpus with no rare words — it
                # is the absence of statistics, and the difference is not
                # cosmetic. At n_chunks == 0 every idf collapses to exactly 1.0
                # (uniform, so IDF weighting silently degrades to the binary
                # overlap it replaced) and `is_identifier` returns True for
                # every term (0 <= 0.02*0), so every query is treated as
                # identifier-heavy. All three consumers would be quietly
                # corrupted rather than degraded. Reachable in production:
                # under TENANT_PROVIDER=multi the web-startup KB bootstrap is
                # skipped, so the global tier is genuinely empty until the
                # seeding job runs.
                #
                # Keyed on the CONSTRUCTED size rather than on whether the
                # payload looked empty: the degenerate state is "this index
                # indexed nothing", and only the built object can answer that.
                self.logger.info(
                    f"KB term index: '{collection_name}' has no platform-tier "
                    f"chunks yet — reranking uses unweighted term overlap"
                )
                return None
        except Exception as e:  # noqa: BLE001
            self.logger.warning(
                f"KB term index unavailable for '{collection_name}': {exception_log_name(e)} — "
                f"reranking falls back to unweighted term overlap"
            )
            return None

        with self._term_stats_lock:
            if self._term_stats_generation.get(collection_name, 0) != generation:
                # A write landed while this build read the documents. The
                # index serves the searches already waiting on it, which only
                # ranks with it, but it is not kept: the next lookup rebuilds.
                self.logger.debug(
                    f"KB term index for '{collection_name}' not cached: the "
                    f"collection was written during the build"
                )
                return stats
            self._term_stats[collection_name] = stats
        self.logger.info(
            f"KB term index built for '{collection_name}': {stats.n_chunks} "
            f"platform-tier chunks"
        )
        return stats

    def _get_or_create_collection(self, collection_name: str):
        """Get or create a KB collection by exact name."""
        metadata = {
            "type": "knowledge_base",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }

        try:
            collection = self.client.get_or_create_collection(
                name=collection_name, metadata=metadata
            )
            self.logger.debug(f"KB collection ready: {collection_name}")
            return collection
        except Exception as e:
            self.logger.error(
                f"Failed to get/create KB collection {collection_name}: {exception_log_name(e)}"
            )
            raise

    def _require_kb_filter_present(
        self, collection_name: str, where: Optional[Dict[str, Any]]
    ) -> None:
        """Refuse a KB query whose `where` clause names no scope key.

        A **presence** check, and only that: it asks whether the clause
        mentions one of ``SCOPE_FILTER_KEYS``, never what the clause does with
        it. ``{"scope": {"$ne": "no-such-scope"}}`` names a scope key and
        returns the entire corpus, and it passes here. It has to: the store
        sees a dict and has no principal to compare it against.

        So this is **not** the tenant control, and it guarantees nothing about
        cross-tenant reads. What it buys is narrow and real — *a query that
        forgot to filter at all cannot run.* Isolation itself comes from
        ``build_kb_scope_filter``, whose output is keyed on the caller's own
        identifiers and conjuncts the caller's enterprise onto every arm, plus
        the AST pin that every filtered KB read derives its clause from it.
        The tenant dimension is the ``enterprise_id`` stamp every KB write the
        service makes carries (**#1168**, refused in :meth:`add_documents` when
        absent), which that builder reads (**#1775**). It is not one of
        ``SCOPE_FILTER_KEYS``: a clause naming only the enterprise would read
        every personal runbook in the tenant, so it stays refused here.

        Exactly where the line falls is exercised against a live ChromaDB in
        ``tests/integration/security/test_kb_tenant_isolation_probe.py``
        (Attack 3).

        Case evidence collections (case_*) are exempt.
        """
        if collection_name != KB_COLLECTION:
            return  # Not the KB collection — no filter check needed

        if not where:
            raise ValueError(
                f"KB queries require scope filter — refusing unscoped search "
                f"on '{collection_name}'. Pass a where clause containing one "
                f"of {SCOPE_FILTER_KEYS}."
            )

        filter_keys = _flatten_filter_keys(where)
        if not filter_keys & SCOPE_FILTER_KEYS:
            raise ValueError(
                f"KB queries require scope filter — where clause {where} "
                f"does not contain any of {SCOPE_FILTER_KEYS}. "
                f"Refusing unscoped search on '{collection_name}'."
            )

    async def _embed_query_or_raise(self, query: str, operation: str) -> List[float]:
        """Embed a query with BGE-M3, raising rather than degrading to ``[]``.

        An unavailable embedder is NOT an empty knowledge base. See
        :mod:`faultmaven.infrastructure.embedding_guard`, which holds the one
        implementation every vector store shares — the case evidence store had
        its own, differently-wrong answer to this until #941, and the point of
        a single implementation is that they cannot drift apart again.
        """
        return await embed_query_or_raise(
            query,
            subject="Knowledge base search",
            operation=operation,
            log=self.logger,
        )

    async def search(
        self,
        collection_name: str,
        query: str,
        k: int = 5,
        where: Optional[Dict[str, Any]] = None,
        query_embedding: Optional[List[float]] = None,
        *,
        admit: AdmitParents,
    ) -> List[Dict[str, Any]]:
        """Search for similar documents in a KB collection, row-checked.

        :meth:`_recall` of ``k`` chunks, then the hits whose parent ``admit``
        does not return are dropped (#2397). The check runs here, after the
        ChromaDB call returns and outside its executor and retry. A full page
        that admission left short of ``k`` is read again deeper
        (:func:`read_deepening`); past that, fewer than ``k`` can come back.

        Args:
            collection_name: Exact ChromaDB collection name (no prefix added).
            query: Search query text.
            k: Number of chunks recalled.
            where: ChromaDB metadata filters. **Required** for faultmaven_kb
                   collection (must include a SCOPE_FILTER_KEYS filter).
            query_embedding: Precomputed vector for ``query``; when None the
                   query is embedded here.
            admit: The admission check (:data:`AdmitParents`).

        Returns:
            Admitted matching documents with content, metadata, and scores.

        Raises:
            TypeError: ``admit`` is not callable, before any ChromaDB call.
            ValueError: If a faultmaven_kb query's `where` clause names no
                key from ``SCOPE_FILTER_KEYS`` — a presence check, not a
                tenant check (see :meth:`_require_kb_filter_present`).
            KnowledgeBaseError: If the embedding model is unavailable. NOT an
                empty result — see :meth:`_embed_query_or_raise`.
            Whatever ``admit`` raises.
        """
        require_admit(admit, reader="KnowledgeVectorStore.search")

        async def judge(hits, size):
            kept = await admitted_hits(hits, admit)
            return kept[:k], len(hits) >= size and len(kept) < k

        kept, _short = await read_deepening(
            lambda size: self._recall(
                collection_name=collection_name,
                query=query,
                k=size,
                where=where,
                query_embedding=query_embedding,
            ),
            judge,
            k,
        )
        return kept

    async def _recall(
        self,
        collection_name: str,
        query: str,
        k: int = 5,
        where: Optional[Dict[str, Any]] = None,
        query_embedding: Optional[List[float]] = None,
    ) -> List[Dict[str, Any]]:
        """The vector recall: ``k`` chunks by similarity, NOT row-checked.

        Private, and only ever reached through :meth:`search` and
        :meth:`hybrid_search`, which apply ``admit`` to what it returns.
        ``query_embedding`` is supplied by a caller that already embedded the
        same text (:meth:`hybrid_search`), so one query is not embedded twice.
        """
        self._require_kb_filter_present(collection_name, where)

        # Embed BEFORE entering call_external: the embedding is a local model
        # call, not the ChromaDB round-trip that the retry/circuit-breaker
        # policy exists for. Raising in the wrapper would burn the full retry
        # budget on a model that cannot recover in seconds, and would charge
        # ChromaDB's circuit breaker for an embedder fault.
        # Falsy rather than ``is None``: an empty list is not a usable vector.
        # Letting it through would hand ChromaDB a malformed query inside
        # ``call_external``, which retries and charges its circuit breaker for
        # what is an embedder-side fault -- precisely what embedding before the
        # wrapper (see above) exists to prevent.
        if not query_embedding:
            query_embedding = await self._embed_query_or_raise(query, "search")

        def _search_wrapper():
            collection = self._get_or_create_collection(collection_name)

            query_params = {
                "query_embeddings": [query_embedding],
                "n_results": k,
                "include": ["documents", "metadatas", "distances"],
            }

            if where:
                query_params["where"] = where

            results = collection.query(**query_params)

            formatted_results = []
            if results["ids"] and results["ids"][0]:
                for i in range(len(results["ids"][0])):
                    formatted_results.append(
                        {
                            "id": results["ids"][0][i],
                            "content": results["documents"][0][i],
                            "metadata": (
                                results["metadatas"][0][i]
                                if results["metadatas"][0]
                                else {}
                            ),
                            "score": cosine_from_chroma_distance(
                                results["distances"][0][i]
                            ),
                        }
                    )

            self.logger.debug(
                f"KB search on '{collection_name}' returned "
                f"{len(formatted_results)} results",
                extra={
                    "collection": collection_name,
                    "query_len": len(query),
                    "results": len(formatted_results),
                },
            )

            return formatted_results

        return await self.call_external(
            operation_name="search",
            call_func=_search_wrapper,
            timeout=10.0,
            retries=2,
            retry_delay=1.0,
        )

    async def read_documents(
        self,
        document_ids: Sequence[str],
        *,
        where: Dict[str, Any],
        admit: AdmitParents,
    ) -> List[Dict[str, Any]]:
        """Known documents' chunks, under the caller's filter and row-checked
        like a search. Nothing is embedded: that is most of a search's time."""
        require_admit(admit, reader="KnowledgeVectorStore.read_documents")
        self._require_kb_filter_present(KB_COLLECTION, where)
        if not document_ids:
            return []
        named = {"parent_document_id": {"$in": list(document_ids)}}

        def _read() -> List[Dict[str, Any]]:
            got = self._get_or_create_collection(KB_COLLECTION).get(
                where={"$and": [where, named]}, include=["documents", "metadatas"]
            )
            rows = zip(got["ids"], got["documents"], got["metadatas"])
            return [{"id": i, "content": t, "metadata": m} for i, t, m in rows]

        chunks = await self.call_external(
            "read_documents", _read, timeout=10.0, retries=1
        )
        admitted = await admitted_hits(chunks, admit)
        return sorted(admitted, key=lambda c: c["metadata"].get("chunk_index") or 0)

    async def holds_any(self, where: Dict[str, Any]) -> bool:
        """See ``IKnowledgeVectorStore.holds_any``. Reads one id."""
        self._require_kb_filter_present(KB_COLLECTION, where)

        def _first() -> bool:
            collection = self._get_or_create_collection(KB_COLLECTION)
            return bool(collection.get(where=where, limit=1, include=[])["ids"])

        return await self.call_external("holds_any", _first, timeout=10.0, retries=1)

    # =========================================================================
    # Hybrid Search: Retrieval + Reranking Pipeline
    # =========================================================================

    async def hybrid_search(
        self,
        collection_name: str,
        query: str,
        k: int = 5,
        where: Optional[Dict[str, Any]] = None,
        context_metadata: Optional[Dict[str, str]] = None,
        filter_mode: str = "soft",
        min_score: Optional[float] = None,
        *,
        admit: AdmitParents,
    ) -> List[Dict[str, Any]]:
        """Two-stage hybrid search: broad recall followed by reranking.

        Stage 1 — Recall: Retrieves candidates from two sources:
          a) Pure vector search (cosine similarity on embeddings)
          b) Keyword-constrained vector search (requires exact keyword
             presence via ChromaDB where_document, then ranks by cosine).
             This catches identifier matches (error codes, service names)
             that pure embedding search misses.

        Stage 2 — Rerank: Scores each candidate chunk on four signals:
          - Vector similarity (original cosine score, 40%)
          - Term overlap (what fraction of query terms appear in chunk, 25%)
          - Metadata match (domain/service alignment + verification, 20%)
          - Freshness (staleness decay based on last_updated, 15%)
        Ties broken by scope priority: personal > team > global.

        Args:
            collection_name: ChromaDB collection name.
            query: Search query text.
            k: Number of results to return.
            where: ChromaDB metadata filters (scope filter required for KB).
            context_metadata: Optional context (domain, service) for
                metadata-aware reranking. When provided, chunks matching
                that domain/service score higher.
            filter_mode: How to apply context_metadata:
                "soft" (default) — boost matching chunks in reranker only.
                "hard" — add domain/service to the ChromaDB where clause
                as a pre-filter, so non-matching chunks never enter Stage 1.
                Use "hard" when extension context is high-confidence.
            min_score: Minimum raw cosine a candidate must carry to be
                returned. Applied BEFORE the top-k cut, which is the only place
                it can go without quietly shortening the result: this list is
                ordered by the reranker's blend, so a caller filtering the
                returned k on cosine afterwards discards from the middle of its
                own window and can be left with two results where it asked for
                ten — enough to fail a downstream corroboration guard on a
                document that was retrieved perfectly well. A floor is an
                admission criterion, so it belongs at admission.
            admit: The admission check (:data:`AdmitParents`, #2397), awaited
                once per page read, with the parents of both arms' candidates after
                the score floor. A candidate whose parent it does not return
                is dropped before the rerank and the top-k cut, so a stray
                chunk never takes an admitted hit's place in the window. When
                an arm's page came back full and admission left fewer than
                ``k``, both arms are read again deeper (:func:`read_deepening`).

        Returns:
            Top-k admitted results sorted by reranked score.

        Raises:
            KnowledgeQueryTooLong: ``query`` is longer than
                ``KB_QUERY_MAX_CHARS``, before anything else runs.
            TypeError: ``admit`` is not callable, before any ChromaDB call.
            Whatever :meth:`search` and ``admit`` raise.
        """
        if len(query) > KB_QUERY_MAX_CHARS:
            raise KnowledgeQueryTooLong(len(query), KB_QUERY_MAX_CHARS)
        require_admit(admit, reader="KnowledgeVectorStore.hybrid_search")
        self._require_kb_filter_present(collection_name, where)

        # Hard filter mode: inject context_metadata into the where clause
        if filter_mode == "hard" and context_metadata:
            where = self._apply_hard_metadata_filter(where, context_metadata)

        # --- Stage 1: Recall ---
        # Cast a wide net: retrieve k*3 from vector, k*2 from keyword-constrained
        recall_k = max(k * 3, 15)  # At least 15 candidates for meaningful reranking

        # One embedding serves the whole sweep. The vector recall and every
        # keyword-constrained probe search the SAME query text, so the vector is
        # loop-invariant; embedding it per probe repeated an identical local
        # model call (~1.2-2.3s each on CPU) and dominated Stage-1 latency.
        query_embedding = await self._embed_query_or_raise(query, "hybrid search")

        lexicon: Dict[str, Any] = {}
        counts: Dict[str, int] = {}

        async def judge(vector_results, size):
            if not lexicon:
                # Corpus statistics for both stages that read them: which query
                # terms are rare enough to be worth an exact-match probe (Stage
                # 1), and how much each one weighs when scoring overlap (Stage
                # 2). Fetched AFTER the first vector search, beside their first
                # consumer: a search that raises, the circuit breaker open
                # included, spends no worker on them. ``None`` is a supported
                # state.
                lexicon["stats"] = stats = await self._term_stats_for(collection_name)
                lexicon["keywords"] = self._extract_search_keywords(query, stats=stats)
            # Keyword-constrained retrieval for identifier-heavy queries, as
            # deep as the vector arm.
            keyword_k = k * 2 * size // recall_k
            keyword_results: List[Dict[str, Any]] = []
            if lexicon["keywords"]:
                keyword_results = await self._keyword_constrained_search(
                    collection_name=collection_name,
                    query_embedding=query_embedding,
                    keywords=lexicon["keywords"],
                    k=keyword_k,
                    where=where,
                )
            counts.update(vector=len(vector_results), keyword=len(keyword_results))

            # Deduplicate: merge keyword results into vector results (keep
            # higher score)
            candidates = self._deduplicate_candidates(vector_results, keyword_results)
            if min_score is not None:
                candidates = [c for c in candidates if c.get("score", 0.0) >= min_score]

            # Row-checked (#2397): before the rerank and the cut, so the window
            # is filled from admitted candidates only.
            admitted = await admitted_hits(candidates, admit)
            full = len(vector_results) >= size or len(keyword_results) >= keyword_k
            thinned = len(admitted) < min(k, len(candidates))
            return admitted, full and thinned

        candidates, _short = await read_deepening(
            lambda size: self._recall(
                collection_name=collection_name,
                query=query,
                k=size,
                where=where,
                query_embedding=query_embedding,
            ),
            judge,
            recall_k,
        )
        stats = lexicon.get("stats")

        if not candidates:
            return []

        # --- Stage 2: Rerank ---
        query_terms = self._extract_query_terms(query)
        reranked = self._rerank(
            candidates=candidates,
            query_terms=query_terms,
            query=query,
            context_metadata=context_metadata or {},
            stats=stats,
        )

        top_k = reranked[:k]

        self.logger.debug(
            f"Hybrid search: {counts['vector']} vector + "
            f"{counts['keyword']} keyword → {len(candidates)} candidates "
            f"→ {len(top_k)} reranked",
            extra={
                "collection": collection_name,
                "vector_count": counts["vector"],
                "keyword_count": counts["keyword"],
                "candidate_count": len(candidates),
                "final_count": len(top_k),
            },
        )

        return top_k

    # ---- Stage 1 helpers ----

    @staticmethod
    def _apply_hard_metadata_filter(
        where: Optional[Dict[str, Any]],
        context_metadata: Dict[str, str],
    ) -> Dict[str, Any]:
        """Inject context_metadata as hard pre-filters into the where clause.

        Adds domain and/or service from case context as additional $and
        conditions on the existing scope filter. This narrows the candidate
        set before ANN search — irrelevant domains never enter Stage 1.
        """
        hard_conditions = []
        if "domain" in context_metadata:
            hard_conditions.append({"domain": context_metadata["domain"]})
        if "service" in context_metadata:
            hard_conditions.append({"service": context_metadata["service"]})

        if not hard_conditions:
            return where or {}

        if where:
            return {"$and": [where] + hard_conditions}
        return (
            {"$and": hard_conditions}
            if len(hard_conditions) > 1
            else hard_conditions[0]
        )

    async def _keyword_constrained_search(
        self,
        collection_name: str,
        query_embedding: List[float],
        keywords: List[str],
        k: int,
        where: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """Vector search constrained to documents containing specific keywords.

        For each extracted keyword, runs a vector search with ChromaDB's
        where_document pre-filter requiring that keyword's presence.
        This is NOT BM25 — it's a binary keyword gate on top of vector ranking.
        The value is catching identifier matches that embeddings miss.
        """
        all_results: List[Dict[str, Any]] = []
        seen_ids: Set[str] = set()

        for keyword in keywords[:3]:
            try:
                results = await self._single_keyword_search(
                    collection_name=collection_name,
                    query_embedding=query_embedding,
                    keyword=keyword,
                    k=k,
                    where=where,
                )
                for result in results:
                    if result["id"] not in seen_ids:
                        seen_ids.add(result["id"])
                        all_results.append(result)
            except KnowledgeBaseError:
                # Retrieval is unavailable, not unproductive. Degrading to the
                # results gathered so far would report a partial keyword sweep
                # as a complete one — the affirmative negative this campaign
                # closes. A per-keyword miss is tolerable; a dead embedder is
                # not, so it must not be caught by the handler below (#943).
                raise
            except Exception as e:
                logger.debug(
                    f"Keyword-constrained search in {collection_name} "
                    f"(keyword_len={len(keyword)}) failed: {exception_log_name(e)}"
                )

        return all_results

    async def _single_keyword_search(
        self,
        collection_name: str,
        query_embedding: List[float],
        keyword: str,
        k: int,
        where: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """Vector search filtered to documents containing a specific keyword.

        Takes the query VECTOR rather than the query text. Every keyword in a
        sweep constrains the same query, so the embedding is loop-invariant:
        embedding here re-ran an identical local model call per keyword. The
        embedder-unavailable failure now surfaces from the single embed in
        :meth:`hybrid_search`, before any keyword is probed.
        """
        where_document = self._where_document_for_keyword(keyword)

        def _search_wrapper():
            collection = self._get_or_create_collection(collection_name)

            query_params = {
                "query_embeddings": [query_embedding],
                "n_results": k,
                "include": ["documents", "metadatas", "distances"],
                "where_document": where_document,
            }

            if where:
                query_params["where"] = where

            results = collection.query(**query_params)

            formatted = []
            if results["ids"] and results["ids"][0]:
                for i in range(len(results["ids"][0])):
                    formatted.append(
                        {
                            "id": results["ids"][0][i],
                            "content": results["documents"][0][i],
                            "metadata": (
                                results["metadatas"][0][i]
                                if results["metadatas"][0]
                                else {}
                            ),
                            "score": cosine_from_chroma_distance(
                                results["distances"][0][i]
                            ),
                        }
                    )
            return formatted

        return await self.call_external(
            operation_name="keyword_search",
            call_func=_search_wrapper,
            timeout=10.0,
            retries=1,
            retry_delay=1.0,
        )

    @staticmethod
    def _extract_search_keywords(
        query: str, stats: Optional[CorpusTermStats] = None
    ) -> List[str]:
        """Extract meaningful keywords for keyword-constrained search.

        Only the first three survive into probes, so the ORDER is the whole
        decision. With corpus statistics the order is: terms the index has SEEN
        first, rarest of those first — the rarest is the one an embedding is
        most likely to have smoothed away — and terms it has not seen last. On
        "qemu cannot write its PID file" the shape-based order spends its slots
        on ``qemu``, ``cannot`` (241 chunks) and ``write`` (98); this order
        spends them on ``PID``, ``write`` and ``file``, and that is what puts
        the right runbook back in the candidate set.

        **Unseen terms are ranked last but never dropped.** The index is built
        over the platform tier alone (see :meth:`_corpus_term_stats`), so a term
        with a document frequency of zero is one of two things: unmatchable
        anywhere, in which case the probe costs one cheap filtered query and
        returns nothing — or present only in the CALLER's own personal or
        team runbooks, in which case that probe is the only thing that will
        ever find them. The probes carry the caller's scope filter, not the
        index's, so they can reach content the index cannot see. Dropping them
        would have made a personal runbook's own identifiers permanently
        unprobeable, which is the flywheel's core case.

        A keyword is looked up as the index's own ``_tokenize`` reads its text,
        which can split one the raw query did not (NFC turns U+037E into ``;``):
        it is seen when every one of its terms is, and ranked by its rarest.

        Without statistics, falls back to the shape patterns as before.
        """
        tokens = _TOKEN_SEPARATORS.split(query)
        keywords = []

        for token in tokens:
            clean = token.strip("?!.()\"'")
            if len(clean) < MIN_KEYWORD_LENGTH:
                continue
            if clean.lower() in _STOP_WORDS:
                continue
            keywords.append(clean)

        if stats is not None:

            def rank(token: str) -> tuple:
                terms = _tokenize(token) or [fold_text(token)]
                seen = all(stats.document_frequency(term) > 0 for term in terms)
                # Certain yield before speculative yield; rarest first within each.
                return (0 if seen else 1, -max(stats.idf(term) for term in terms))

            keywords.sort(key=rank)
            return keywords

        # Sort: identifier-like tokens first (highest keyword search value)
        def identifier_score(token: str) -> int:
            return sum(1 for p in IDENTIFIER_PATTERNS if p.search(token))

        keywords.sort(key=identifier_score, reverse=True)
        return keywords

    @staticmethod
    def _where_document_for_keyword(keyword: str) -> Dict[str, Any]:
        """Build a CASE-INSENSITIVE ``where_document`` clause for one keyword.

        ChromaDB's ``$contains`` is a case-sensitive substring test, and the
        keyword handed to it is whatever the user typed. Measured on the shipped
        pack: ``ENOSPC`` matches 11 chunks and ``enospc`` matches 0; ``PID``
        matches 42 and ``pid`` matches 98. So the yield of the exact-match arm —
        the arm that exists precisely to catch identifiers embeddings miss —
        depended on the reporter's shift key, and silently: a probe that matches
        nothing is indistinguishable from a term the corpus does not hold.

        Expressed as an ``$or`` over the case variants rather than a regex: the
        keyword is user input, and a regex would make its punctuation meaningful.
        The keyword's own case variants come first, so a chunk holding it as
        typed always gates in. Then come the cases of its NFC form, each in NFC
        and NFD, the stored text's two usual forms, so ``résumé`` gates in a
        chunk that spells it either way (#3160). Those cases are taken in NFC
        because ``title()`` capitalizes the letter after an NFD mark.
        """
        word = unicodedata.normalize("NFC", keyword)
        cases = [keyword, keyword.lower(), keyword.upper(), keyword.title()]
        nfc_cases = (word, word.lower(), word.upper(), word.title())
        forms = [unicodedata.normalize(f, c) for c in nfc_cases for f in ("NFC", "NFD")]
        variants = list(dict.fromkeys(cases + forms))
        if len(variants) == 1:
            return {"$contains": variants[0]}
        return {"$or": [{"$contains": v} for v in variants]}

    @staticmethod
    def _deduplicate_candidates(
        vector_results: List[Dict[str, Any]],
        keyword_results: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Merge two result lists, keeping the higher-scoring entry for duplicates."""
        by_id: Dict[str, Dict[str, Any]] = {}

        for result in vector_results:
            by_id[result["id"]] = result

        for result in keyword_results:
            rid = result["id"]
            if rid not in by_id or result["score"] > by_id[rid]["score"]:
                by_id[rid] = result

        return list(by_id.values())

    # ---- Stage 2: Reranker ----

    @staticmethod
    def _extract_query_terms(query: str) -> List[str]:
        """Extract non-stop-word terms from query for term overlap scoring."""
        return [t for t in _tokenize(query) if t not in _STOP_WORDS]

    @staticmethod
    def _query_has_identifier(
        query: str,
        query_terms: List[str],
        stats: Optional[CorpusTermStats],
    ) -> bool:
        """Does this query name something specific enough to rank lexically on?

        Rarity IN THIS CORPUS when statistics exist, spelling otherwise. The
        shape patterns answer a different question than the one being asked:
        they recognise how identifiers are conventionally WRITTEN (CamelCase,
        ``ERR-500``, dotted names), and the terms that discriminate hardest in
        operational text are ordinary-looking lowercase words — ``qemu``,
        ``enospc``, ``libvirt`` — that no shape rule separates from ``cannot``.
        Document frequency separates them exactly, and it needs no list to be
        kept up to date as the KB grows new vocabulary.
        """
        if stats is not None and query_terms:
            return any(stats.is_identifier(t) for t in query_terms)
        return any(p.search(query) for p in IDENTIFIER_PATTERNS) if query else False

    @classmethod
    def _rerank(
        cls,
        candidates: List[Dict[str, Any]],
        query_terms: List[str],
        context_metadata: Dict[str, str],
        query: str = "",
        stats: Optional[CorpusTermStats] = None,
    ) -> List[Dict[str, Any]]:
        """Score and sort candidates using multiple retrieval signals.

        Signals:
          1. Vector similarity (original cosine score from ChromaDB)
          2. Term overlap (IDF-weighted share of the query's discriminating
             vocabulary found in the chunk)
          3. Metadata match (domain/service alignment + verification level)
          4. Freshness (staleness penalty based on last_updated)

        Dynamic weights: When the query names something rare in the corpus (or,
        with no statistics, something that LOOKS like an identifier), term
        overlap weight shifts from 25% to 40% and vector similarity drops from
        40% to 25%.

        **"Dynamic" overstates it on real input.** The trigger is ``any`` term
        under ``IDENTIFIER_DF_RATIO``, and the longer a query is the more
        certain it becomes that at least one of its words is rare in a
        technical corpus — including ordinary English that simply is not
        runbook vocabulary. Measured over 34 statements against the shipped
        pack it fires on 30, on terms like ``getting``, ``morning``,
        ``browsers`` and ``we``. So for narrative problem statements these
        weights are effectively CONSTANT at the identifier profile. That
        profile measured better than the other one on the same set, so the
        behaviour is not a defect — the description was.

        The blend is written back as ``rerank_score`` — the number this list is
        ORDERED by. It used to be discarded at the return, leaving every
        consumer reading ``score`` (the raw cosine) and unable to see, or act
        on, the quantity that had actually decided the ranking. The two are
        kept as separate fields rather than reconciled into one because they are
        answers to different questions: ``score`` is absolute and calibrated, so
        admission floors belong on it; ``rerank_score`` is relative to this
        candidate set, so ordering belongs on it. See the module docstring.

        Only ``rerank_score`` is written back. Two further fields
        (``term_coverage``, ``identity_terms_in_query``) were carried out for
        the KB cause seeder's grounding gate and went with it (fm#1295): a
        consumer that must decide whether to ACT on a hit, rather than show
        it, needs lexical evidence the chunk alone cannot give, and none
        remains. The measurements behind that gate are recorded in
        ``docs/archive/2026/09/kb-cause-seeder/``.

        Ties broken by scope priority: personal > team > global.
        """
        # Select weights based on query characteristics
        has_identifiers = cls._query_has_identifier(query, query_terms, stats)
        if has_identifiers:
            w_vector = RERANK_WEIGHT_VECTOR_ID
            w_term = RERANK_WEIGHT_TERM_OVERLAP_ID
            w_meta = RERANK_WEIGHT_METADATA_ID
            w_fresh = RERANK_WEIGHT_FRESHNESS_ID
        else:
            w_vector = RERANK_WEIGHT_VECTOR
            w_term = RERANK_WEIGHT_TERM_OVERLAP
            w_meta = RERANK_WEIGHT_METADATA
            w_fresh = RERANK_WEIGHT_FRESHNESS

        scored: List[tuple] = []
        # ``query`` is typed ``str`` with a "" default, but callers reach this
        # through layers that can hand it None; crashing here would surface as
        # "the knowledge base failed" on a search that was fine.
        query_lower = (query or "").lower()

        for candidate in candidates:
            content = candidate.get("content", "")
            metadata = candidate.get("metadata", {})

            # Signal 1: Vector similarity — TRUE cosine, because `search` and
            # `_single_keyword_search` convert through
            # cosine_from_chroma_distance. The weights above are only
            # meaningful against that scale: they blend this with three
            # genuine 0-1 signals, so feeding it the raw `1 - distance`
            # (= 2*cos - 1) silently doubled this signal's slope and made
            # RERANK_WEIGHT_VECTOR describe a blend it did not configure
            # (#1072). Any future change to what `score` carries must come
            # back here.
            vector_score = candidate.get("score", 0.0)

            # Signal 2: Term overlap — what share of the query's DISCRIMINATING
            # vocabulary is in this chunk
            term_overlap = cls._compute_term_overlap(query_terms, content, stats=stats)

            # Signal 3: Metadata match — domain/service alignment + verification
            metadata_score = cls._compute_metadata_score(metadata, context_metadata)

            # Signal 4: Freshness — penalize stale content
            freshness_score = cls._compute_freshness_score(metadata)

            # Weighted combination
            final_score = (
                w_vector * vector_score
                + w_term * term_overlap
                + w_meta * metadata_score
                + w_fresh * freshness_score
            )

            # The number the sort is about to happen on, kept ON the candidate.
            # Discarding it made the ordering of a hybrid result unexplainable
            # from the result itself, and left every downstream threshold
            # filtering a different quantity than the one that had ranked the
            # list (#1272).
            candidate["rerank_score"] = final_score

            # Scope priority for tiebreaking (lower = better)
            scope = metadata.get("scope", "global")
            scope_tiebreak = -SCOPE_PRIORITY.get(scope, 2)

            scored.append((final_score, scope_tiebreak, candidate))

        # Sort descending by score, then by scope priority
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)

        return [entry[2] for entry in scored]

    @staticmethod
    def _compute_term_overlap(
        query_terms: List[str],
        content: str,
        stats: Optional[CorpusTermStats] = None,
    ) -> float:
        """Share of the query's IDF mass that appears in the chunk content.

        With corpus statistics this is the inverse-document-frequency half of
        BM25 (there is still no term-frequency component, deliberately: a
        runbook that says ``enospc`` six times is not six times more about it).
        Without them it degrades to the binary fraction it used to be always —
        which counted ``pid`` (84 of 1297 chunks) exactly as much as ``enospc``
        (11), so a query was scored on how many of its words appeared rather
        than on whether the words that identify the problem appeared. In prose
        where every document says "service", "error" and "failed", that is the
        difference between a relevance signal and a language model of the
        corpus.

        Terms are tested as substrings of the folded (``fold_text``) chunk text, which
        is what this signal has always done: a per-candidate RANKING signal,
        where a substring hit on a longer word costs a little accuracy in an
        ordering and nothing more.

        **Nothing admits on this value, and nothing should.** It is a share of
        the QUERY's vocabulary, so it is highest for queries that identify
        least: "The application is slow." scores 1.000 against seven runbooks it
        names nothing of, above the 0.926 a specific symptom statement reaches
        against its correct one. The KB cause seeder's gate once thresholded it
        and admitted 36 off-domain runbooks for 1 on-domain one before that arm
        was removed (#1285; record in ``docs/archive/2026/09/kb-cause-seeder/``).
        A ranking signal is not an admission criterion, which is the same
        distinction ``rerank_score`` and ``score`` keep in the module docstring.
        """
        if not query_terms:
            return 0.0

        content_lower = fold_text(content)
        if stats is None:
            hits = sum(1 for term in query_terms if term in content_lower)
            return hits / len(query_terms)

        unique = set(query_terms)
        total = sum(stats.idf(term) for term in unique)
        if total <= 0:
            return 0.0
        hit = sum(stats.idf(term) for term in unique if term in content_lower)
        return hit / total

    @staticmethod
    def _compute_metadata_score(
        chunk_metadata: Dict[str, Any],
        context_metadata: Dict[str, str],
    ) -> float:
        """Score based on metadata alignment and runbook lifecycle status.

        Components:
          - Domain match: +0.3 if chunk domain matches the context domain
          - Service match: +0.3 if chunk service matches the context service
          - Status boost/penalty (frontmatter lifecycle values):
              verified → +0.4, in-review → +0.1
              stale → -0.2, draft → -0.1, deprecated → -0.3

        Domain/service matching is case-insensitive and whitespace-trimmed:
        the caller's value is free text (a page context reading "PostgreSQL"),
        while chunk frontmatter is curated ("postgresql"). A raw ``==`` would
        miss the most common real-world alignment. No live caller supplies
        ``context_metadata`` today (#1880); the source the retrieval design
        names is the copilot's page context, which is not built.

        The components sum on [-0.3, 1.0] and are mapped onto [0, 1] rather than
        truncated at zero. Truncation destroyed the demotion half of the signal
        outright: with no case context, ``draft`` (-0.1), ``stale`` (-0.2) and
        ``deprecated`` (-0.3) all clamped to 0.0, so a runbook its author had
        marked DEPRECATED scored exactly as well as one merely unreviewed, and
        the lifecycle ordering this function documents held only above zero.
        The map is affine, so every relative gap between the documented
        components is preserved — only the floor moves.
        """
        score = 0.0

        # Domain/service match against case context (if provided). Normalize
        # both sides so free-text case context matches curated frontmatter.
        if context_metadata:
            ctx_domain = context_metadata.get("domain", "").strip().lower()
            ctx_service = context_metadata.get("service", "").strip().lower()

            chunk_domain = str(chunk_metadata.get("domain", "")).strip().lower()
            chunk_service = str(chunk_metadata.get("service", "")).strip().lower()

            if ctx_domain and chunk_domain == ctx_domain:
                score += 0.3
            if ctx_service and chunk_service == ctx_service:
                score += 0.3

        # Runbook lifecycle status → trust signal (``_STATUS_WEIGHTS``); a
        # status outside the vocabulary contributes nothing.
        status = chunk_metadata.get("status", "")
        if isinstance(status, str):
            score += _STATUS_WEIGHTS.get(status, 0.0)

        return (max(_METADATA_SCORE_MIN, min(1.0, score)) - _METADATA_SCORE_MIN) / (
            1.0 - _METADATA_SCORE_MIN
        )

    @staticmethod
    def _compute_freshness_score(metadata: Dict[str, Any]) -> float:
        """Freshness score with decay based on age.

        Uses a half-life decay: score = 1 / (1 + age_days / HALF_LIFE).
        Content with no last_updated gets a neutral score of 0.5.
        """
        last_updated = metadata.get("last_updated")
        if not last_updated:
            return 0.5  # Neutral — no data, don't penalize or boost

        try:
            if "T" in str(last_updated):
                updated_dt = datetime.fromisoformat(
                    str(last_updated).replace("Z", "+00:00")
                )
            else:
                updated_dt = datetime.strptime(str(last_updated), "%Y-%m-%d").replace(
                    tzinfo=timezone.utc
                )

            age_days = max(0, (datetime.now(timezone.utc) - updated_dt).days)
            return 1.0 / (1.0 + age_days / STALENESS_HALF_LIFE_DAYS)

        except (ValueError, TypeError):
            return 0.5  # Parse failure — neutral

    # =========================================================================
    # Document Management
    # =========================================================================

    async def add_documents(
        self,
        documents: List[Dict[str, Any]],
        embeddings: Optional[List[List[float]]] = None,
        collection_name: str = KB_COLLECTION,
    ) -> None:
        """Add documents to a KB collection.

        Args:
            documents: List of dicts with 'id', 'content', and optional 'metadata'.
            embeddings: Pre-computed embedding vectors, one per document.
            collection_name: Exact ChromaDB collection name.

        Raises:
            ValueError: If any document's metadata is not a dict (or None), or
                carries a key ``VectorMetadata`` does not declare. The schema
                is an allowlist, so an undeclared key would otherwise be
                dropped in silence and read back later as the reader's
                fallback (#912). Also, for the KB collection only, if any
                document's metadata lacks a non-blank ``enterprise_id``
                (#1168) — see :meth:`VectorMetadata.require_enterprise_id_value`.
        """
        # Refused OUTSIDE call_external, deliberately (fm#1035). A malformed
        # metadata dict is a deterministic programming error, not a ChromaDB
        # failure: raised inside the wrapper it would burn the retry budget
        # and count towards the circuit breaker this store shares with the KB
        # read path — enough bad writes would open it and fail healthy KB
        # searches too.
        #
        # ONE normalization, used by the guard AND the write below. "No
        # metadata" means {} whether the key is absent or present-but-None —
        # two expressions differing by a `.get` default would let the shape
        # the guard waves through (metadata: None) become an AttributeError
        # inside the wrapper, which is the breaker-poisoning failure this
        # placement exists to prevent. A non-dict is refused here for the
        # same reason: it must never reach `.items()`.
        #
        # Refusal only: the inline sanitization below stays this writer's
        # storage semantics — the guard fixes which KEYS a row may carry, not
        # how values are encoded.
        metadatas: List[Dict[str, Any]] = []
        for doc in documents:
            md = doc.get("metadata")
            if md is None:
                md = {}
            if not isinstance(md, dict):
                raise ValueError(
                    f"Vector metadata for document {doc.get('id')!r} must be "
                    f"a dict or None, got {type(md).__name__} — refusing "
                    f"before the external-call machinery sees it."
                )
            VectorMetadata.reject_undeclared_keys(md)
            # Every KB chunk names its owning tenant (#1168): the key slice 2
            # (#1775) conjuncts on read. Refused here, at the one store every
            # KB write the service makes goes through (the container wires no
            # other), so a new service writer cannot skip the stamp. It is the
            # only writer of the KB collection in this codebase (#1782).
            # Case-evidence collections are scoped by case and carry no stamp.
            if collection_name == KB_COLLECTION:
                VectorMetadata.require_enterprise_id_value(
                    md.get("enterprise_id"), document_id=doc.get("id")
                )
            metadatas.append(md)

        # `id` and `content` are read out here for the same reason the metadata
        # is: a document missing either raises a deterministic KeyError, and
        # every raise inside the wrapper below is retried and charged to the
        # breaker this store shares with the KB read path. Reading all three
        # fields in one place is also what keeps them from drifting apart —
        # the null-metadata hole this guard closed existed because the check
        # and the write derived the same field through two expressions.
        try:
            ids = [doc["id"] for doc in documents]
            contents = [doc["content"] for doc in documents]
        except KeyError as e:
            raise ValueError(
                f"Vector document is missing required field {e} — refusing "
                f"before the external-call machinery sees it."
            ) from e

        # One per call, shared by its attempts (see _WriteMarker).
        marker = _WriteMarker(self, collection_name)

        def _add_wrapper():
            collection = self._get_or_create_collection(collection_name)

            sanitized_metadatas = []
            for md in metadatas:
                sanitized = {}
                for k, v in md.items():
                    if v is None:
                        continue
                    if isinstance(v, (str, int, float, bool)):
                        sanitized[k] = v
                    else:
                        sanitized[k] = str(v)
                sanitized_metadatas.append(sanitized)

            add_kwargs: Dict[str, Any] = dict(
                ids=ids, documents=contents, metadatas=sanitized_metadatas
            )
            if embeddings is not None:
                add_kwargs["embeddings"] = embeddings
            marker.reached(collection)
            try:
                collection.add(**add_kwargs)
            finally:
                # After the write lands, in its own thread: whatever becomes of the
                # caller's await, no build that read before it is cached (see
                # _invalidate_term_stats). The token other stores read moves
                # in marker.attempts, once this attempt ends.
                self._invalidate_term_stats(collection_name)

            self.logger.info(
                f"Added {len(documents)} documents to KB collection "
                f"'{collection_name}'",
                extra={
                    "collection": collection_name,
                    "doc_count": len(documents),
                },
            )

        # Invalidated BEFORE the write, not after: the write may raise partway
        # through a retry ladder having already added rows, and a stats object
        # kept because the call "failed" would then describe a corpus that no
        # longer exists. Dropping it early costs one rebuild and can never be
        # stale.
        self._invalidate_term_stats(collection_name)

        await self.call_external(
            operation_name="add_documents",
            call_func=marker.attempts(_add_wrapper),
            # A write: awaited to its end, so its caller never compensates
            # for a write still landing (#2056).
            timeout=None,
            retries=2,
            retry_delay=2.0,
        )

    async def get_document_count(self, collection_name: str) -> int:
        """Get number of documents in a KB collection."""

        def _count_wrapper():
            try:
                collection = self.client.get_collection(name=collection_name)
                count = collection.count()
                self.logger.debug(
                    f"KB collection '{collection_name}' has {count} documents"
                )
                return count
            except Exception:
                return 0

        return await self.call_external(
            operation_name="get_document_count",
            call_func=_count_wrapper,
            timeout=5.0,
            retries=1,
            retry_delay=1.0,
        )

    async def delete_documents_by_parent_id(
        self,
        parent_document_id: str,
        collection_name: str = KB_COLLECTION,
        *,
        retries: int = 2,
    ) -> int:
        """Delete all chunks of a parent document from a KB collection.

        The KB write path (``add_documents``) tags every chunk with
        ``metadata.parent_document_id``; this is its inverse, for an id whose
        row is gone, incomplete or being deleted. No writer calls it to replace a
        document's chunks (#2388): a chunk is served only under its row's generation.

        ``retries`` is the number of further attempts after a failed one, with
        backoff sleeps between them. ``KnowledgeService.delete_document`` calls
        this once it has marked the row, with the default retries; a failure leaves
        the delete to the finisher (#3566). No ``call_external`` timeout bounds it:
        this is a write, so it passes none and is awaited to its end. On the
        ``HttpClient`` arm the client's per-phase timeout bounds each request;
        on a local ``PersistentClient`` the calls run on the loop thread.

        Returns the number of chunks deleted (0 if the parent has no chunks).
        """

        marker = _WriteMarker(self, collection_name)

        def _delete_wrapper() -> int:
            collection = self._get_or_create_collection(collection_name)
            results = collection.get(
                where={"parent_document_id": parent_document_id},
                include=[],
            )
            chunk_ids = results.get("ids", [])
            if not chunk_ids:
                return 0
            marker.reached(collection)
            try:
                collection.delete(ids=chunk_ids)
            finally:
                # After the write lands, in its own thread: whatever becomes of the
                # caller's await, no build that read before it is cached (see
                # _invalidate_term_stats). The token other stores read moves
                # in marker.attempts, once this attempt ends.
                self._invalidate_term_stats(collection_name)
            self.logger.info(
                f"Deleted {len(chunk_ids)} chunks for parent "
                f"{parent_document_id} from KB collection '{collection_name}'"
            )
            return len(chunk_ids)

        self._invalidate_term_stats(collection_name)

        return await self.call_external(
            operation_name="delete_documents_by_parent_id",
            call_func=marker.attempts(_delete_wrapper),
            # A write: awaited to its end, so its caller never compensates
            # for a write still landing (#2056).
            timeout=None,
            retries=retries,
            retry_delay=1.0,
        )

    async def delete_generation(
        self,
        parent_document_id: str,
        generation: str,
        collection_name: str = KB_COLLECTION,
    ) -> List[str]:
        """Delete one parent's chunks of one ``vector_generation``, and nothing
        else (#2388, ruling (i)).

        The one in-process delete a writer makes: after the commit that switched
        a row away from ``generation`` is known to have landed, that
        generation's chunks are never served again. The ``where`` names both
        keys, so another generation of the parent, another parent's chunks of
        the generation and a chunk with no generation stay (measured on chromadb
        1.5.8; a generation with no chunks is a no-op). It never deletes by
        parent alone: both arguments must be non-empty strings. An id-only
        ``get`` reads what matched, so the return is what was deleted.

        Returns the chunk ids deleted.
        """
        for name, value in (
            ("parent_document_id", parent_document_id),
            ("generation", generation),
        ):
            if not (isinstance(value, str) and value):
                raise ValueError(
                    f"delete_generation requires a non-empty {name}: it never "
                    "deletes by parent alone"
                )
        where = {
            "$and": [
                {"parent_document_id": parent_document_id},
                {"vector_generation": generation},
            ]
        }

        marker = _WriteMarker(self, collection_name)

        def _delete_wrapper() -> List[str]:
            try:
                collection = self.client.get_collection(name=collection_name)
            except NotFoundError:
                return []
            matched = list(collection.get(where=where, include=[]).get("ids") or [])
            if not matched:
                return []
            marker.reached(collection)
            try:
                collection.delete(ids=matched, where=where)
            finally:
                # As the other deletes do (see _invalidate_term_stats).
                self._invalidate_term_stats(collection_name)
            self.logger.info(
                f"Deleted {len(matched)} chunk(s) of generation {generation} of "
                f"{parent_document_id} from KB collection '{collection_name}'"
            )
            return matched

        self._invalidate_term_stats(collection_name)

        return await self.call_external(
            operation_name="delete_generation",
            call_func=marker.attempts(_delete_wrapper),
            # A write: awaited to its end (#2056).
            timeout=None,
            retries=1,
            retry_delay=1.0,
        )

    async def get_generation_chunks(
        self, parent_document_id: str, generation: str
    ) -> List[Tuple[int, str, List[float]]]:
        where = {"parent_document_id": parent_document_id}
        where = {"$and": [where, {"vector_generation": generation}]}

        def _get() -> List[Tuple[int, str, List[float]]]:
            got = self.client.get_collection(name=KB_COLLECTION).get(
                where=where, include=["metadatas", "documents", "embeddings"]
            )
            rows = zip(got["metadatas"], got["documents"], got.get("embeddings", []))
            return sorted((md.get("chunk_index"), t, list(v)) for md, t, v in rows)

        return await self.call_external(
            "get_generation_chunks", _get, timeout=10.0, retries=1
        )

    async def list_all_chunk_ids_by_parent(
        self,
        collection_name: str = KB_COLLECTION,
    ) -> Dict[str, List[str]]:
        """Every chunk id in a collection, grouped by the parent its id names.

        Lets the bootstrap reconcile pass compare the vector index against the
        ``knowledge_items`` rows (the source of truth) to find drift in either
        direction — vectors with no row (orphans to delete) and rows with no
        vectors (orphans to warn about). The keys are the distinct parents;
        the values are the chunk ids observed for each, so the caller deletes
        exactly what it saw (#2017).

        Derives the parent from each chunk **id** (``{item_id}_chunk_{N}_{gen}``) rather
        than pulling every chunk's full metadata payload — ``include=[]`` returns
        only ids, so the per-boot cost scales with id count, not metadata size, and
        a chunk missing the ``parent_document_id`` metadata key is still resolved
        (item_ids never contain ``_chunk_``).
        """

        def _list_wrapper() -> Dict[str, List[str]]:
            try:
                collection = self.client.get_collection(name=collection_name)
            except NotFoundError:
                # Collection absent → nothing indexed yet. Any OTHER error
                # (transport, corruption) propagates to call_external rather than
                # being silently flattened to an empty index.
                return {}
            results = collection.get(include=[])
            return _group_chunk_ids_by_parent(results.get("ids", []) or [])

        return await self.call_external(
            operation_name="list_all_chunk_ids_by_parent",
            call_func=_list_wrapper,
            timeout=10.0,
            retries=1,
            retry_delay=1.0,
        )

    async def list_chunk_ids_by_parent(
        self,
        where: Dict[str, Any],
        collection_name: str = KB_COLLECTION,
    ) -> Dict[str, List[str]]:
        """Chunk ids matching ``where``, grouped by the parent their id names.

        The authored-orphan sweep's listing (#1982): one enterprise's chunks
        (``{"enterprise_id": E}``), or the chunks no listed enterprise owns
        (``{"enterprise_id": {"$nin": [...]}}``). Ids only — ``include=[]`` —
        like :meth:`list_all_chunk_ids_by_parent`, so no chunk text or metadata
        crosses a tenant boundary. Never unfiltered: a missing ``where`` is
        refused rather than read as "every chunk".

        The parent is derived from the id (``{item_id}_chunk_{N}_{gen}``) for the
        same reason :meth:`list_all_chunk_ids_by_parent` derives it: a chunk
        missing the ``parent_document_id`` key still resolves. The chunk ids
        are kept so the caller deletes exactly what it observed.
        """
        if not where:
            raise ValueError(
                "list_chunk_ids_by_parent requires a where clause — an "
                "unfiltered listing is list_all_chunk_ids_by_parent' alone."
            )

        def _list_wrapper() -> Dict[str, List[str]]:
            try:
                collection = self.client.get_collection(name=collection_name)
            except NotFoundError:
                return {}
            results = collection.get(where=where, include=[])
            return _group_chunk_ids_by_parent(results.get("ids", []) or [])

        return await self.call_external(
            operation_name="list_chunk_ids_by_parent",
            call_func=_list_wrapper,
            timeout=10.0,
            retries=1,
            retry_delay=1.0,
        )

    async def delete_chunk_ids(
        self,
        chunk_ids: Iterable[str],
        where: Dict[str, Any],
        collection_name: str = KB_COLLECTION,
    ) -> List[str]:
        """Delete exactly these chunk ids, and only those still matching ``where``.

        The authored-orphan sweep's delete (#1982). Deletes the intersection of
        the ids the caller observed and ``where`` (the enterprise stamp it
        listed them under), never "every chunk of these parents": a chunk
        another enterprise's stamp carries, or one rewritten under a different
        stamp since the listing, is not touched. ChromaDB 1.5.8 applies
        ``delete(ids=..., where=...)`` as that intersection; the ``get`` before
        it asks the same question so the return value is what was deleted,
        not what was asked for.

        Returns the chunk ids deleted.
        """
        if not where:
            raise ValueError(
                "delete_chunk_ids requires a where clause — the sweep deletes "
                "only chunks still carrying the stamp it listed them under."
            )
        return await self._delete_observed_ids(
            "delete_chunk_ids", chunk_ids, where, collection_name
        )

    async def delete_observed_chunk_ids(
        self,
        chunk_ids: Iterable[str],
        collection_name: str = KB_COLLECTION,
    ) -> List[str]:
        """Delete exactly these chunk ids, with no metadata condition (#2017).

        The built-in reconcile's delete. Its listing
        (:meth:`list_all_chunk_ids_by_parent`) reads ids and no stamp, so the
        delete is keyed on the same thing it observed: a chunk with no
        ``parent_document_id`` key is removed like any other. Same single
        id-delete path as :meth:`delete_chunk_ids`; only the scope differs.

        Returns the chunk ids deleted.
        """
        return await self._delete_observed_ids(
            "delete_observed_chunk_ids", chunk_ids, None, collection_name
        )

    async def restamp_chunk_ids(
        self,
        chunk_ids: Iterable[str],
        enterprise_id: str,
        where: Dict[str, Any],
        collection_name: str = KB_COLLECTION,
    ) -> List[str]:
        """Write ``enterprise_id`` onto these chunk ids, only those matching ``where``.

        The enterprise-stamp backfill's write (#1777), shaped like
        :meth:`delete_chunk_ids`: an id-only ``get`` finds which of the
        observed ids still carry the stamp they were listed under (``where``),
        and ``collection.update`` writes only those. The guard holds as of that
        ``get``, not the ``update``, which takes no ``where``: a stamp written
        between the two is overwritten with ``enterprise_id``, the row's
        enterprise, which is what every writer stamps. A vanished id is
        skipped, not created.

        ``update`` merges into the chunk's metadata: every other key, the
        document and the embedding are kept. Never ``add``, which is
        insert-or-ignore on an existing id. Measured on chromadb 1.5.8
        in-process and on the 1.0.10 server Cloud runs (a local
        ``chromadb/chroma:1.0.10`` driven by the 1.5.8 ``HttpClient``,
        2026-10-26): ``update`` merges, ``$nin`` matches a missing key,
        ``get(ids, where)`` is the intersection, and ``update`` on a missing id
        is a no-op.

        Returns the given ids that carry ``enterprise_id`` after the call, read
        back id-only. A retry after a write that landed then finds nothing to
        update and still returns them; an id deleted before the write is not
        returned.
        """
        if not where:
            raise ValueError(
                "restamp_chunk_ids requires a where clause — the backfill "
                "rewrites only chunks still carrying the stamp it listed them "
                "under."
            )
        if not isinstance(enterprise_id, str) or not enterprise_id.strip():
            raise ValueError("restamp_chunk_ids requires a non-blank enterprise_id")
        ids = list(chunk_ids)
        if not ids:
            return []
        stamped = {"enterprise_id": enterprise_id}

        marker = _WriteMarker(self, collection_name)

        def _restamp_wrapper() -> List[str]:
            try:
                collection = self.client.get_collection(name=collection_name)
            except NotFoundError:
                return []
            matched = list(
                collection.get(ids=ids, where=where, include=[]).get("ids") or []
            )
            if matched:
                marker.reached(collection)
                try:
                    collection.update(ids=matched, metadatas=[stamped] * len(matched))
                finally:
                    # As the delete does (see _invalidate_term_stats).
                    self._invalidate_term_stats(collection_name)
                self.logger.info(
                    f"Restamped {len(matched)} observed chunk(s) in KB collection "
                    f"'{collection_name}' with enterprise_id={enterprise_id}"
                )
            return list(
                collection.get(ids=ids, where=stamped, include=[]).get("ids") or []
            )

        self._invalidate_term_stats(collection_name)

        return await self.call_external(
            operation_name="restamp_chunk_ids",
            call_func=marker.attempts(_restamp_wrapper),
            # A write: awaited to its end, like the delete (#2056).
            timeout=None,
            retries=2,
            retry_delay=1.0,
        )

    async def _delete_observed_ids(
        self,
        operation_name: str,
        chunk_ids: Iterable[str],
        where: Optional[Dict[str, Any]],
        collection_name: str,
    ) -> List[str]:
        ids = list(chunk_ids)
        if not ids:
            return []

        marker = _WriteMarker(self, collection_name)

        def _delete_wrapper() -> List[str]:
            try:
                collection = self.client.get_collection(name=collection_name)
            except NotFoundError:
                return []
            scope = {"where": where} if where else {}
            matched = list(
                collection.get(ids=ids, include=[], **scope).get("ids") or []
            )
            if not matched:
                return []
            marker.reached(collection)
            try:
                collection.delete(ids=matched, **scope)
            finally:
                # After the write lands, in its own thread: whatever becomes of the
                # caller's await, no build that read before it is cached (see
                # _invalidate_term_stats). The token other stores read moves
                # in marker.attempts, once this attempt ends.
                self._invalidate_term_stats(collection_name)
            self.logger.info(
                f"Deleted {len(matched)} observed chunk(s) from KB collection "
                f"'{collection_name}'"
            )
            return matched

        self._invalidate_term_stats(collection_name)

        return await self.call_external(
            operation_name=operation_name,
            call_func=marker.attempts(_delete_wrapper),
            # A write: awaited to its end, so its caller never compensates
            # for a write still landing (#2056).
            timeout=None,
            retries=2,
            retry_delay=1.0,
        )
