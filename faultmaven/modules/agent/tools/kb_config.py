"""
KB Configuration Strategy Interface

Defines the contract for KB-specific behavior.
Each knowledge base type provides its own implementation.

Design Principle: Adding new KB type = create new config, zero changes to DocumentQATool.
"""

from abc import ABC, abstractmethod
from typing import Optional


class KBConfig(ABC):
    """
    Abstract interface for KB-specific configuration.

    Each KB type (Case Evidence, User KB, Global KB, etc.) provides
    its own implementation defining:
    - Collection naming pattern
    - Metadata formatting
    - Citation style
    - System prompt
    - Cache TTL
    - Response formatting
    - Relevance threshold (opt-in noise-floor refuse)

    This enables DocumentQATool to remain KB-neutral.
    """

    @abstractmethod
    def get_collection_name(self, scope_id: Optional[str]) -> str:
        """
        Get ChromaDB collection name for this KB type.

        Args:
            scope_id: Scoping identifier (case_id, user_id, etc.) or None

        Returns:
            Collection name (e.g., "case_123", "user_456_kb", "global_kb")

        Raises:
            ValueError: If scope_id required but not provided
        """
        pass

    @abstractmethod
    def format_chunk_metadata(self, metadata: dict, score: float) -> str:
        """
        Format chunk metadata for context display.

        Args:
            metadata: Chunk metadata from vector store
            score: Similarity score

        Returns:
            Formatted metadata string (e.g., "Source: app.log, Line: 42, Score: 0.95")
        """
        pass

    @abstractmethod
    def extract_source_name(self, metadata: dict) -> str:
        """
        Extract source name from chunk metadata.

        Args:
            metadata: Chunk metadata from vector store

        Returns:
            Source name (e.g., "app.log", "Database Runbook", "KB-1234")
        """
        pass

    @abstractmethod
    def get_citation_format(self) -> str:
        """
        Get citation format guidance for synthesis prompt.

        Returns:
            Citation format description (e.g., "line numbers and timestamps")
        """
        pass

    @abstractmethod
    def format_response(
        self, answer: str, sources: list, chunk_count: int, confidence: float
    ) -> str:
        """
        Format final response for agent consumption.

        Args:
            answer: Synthesis LLM answer
            sources: List of source names
            chunk_count: Number of chunks used
            confidence: Average similarity score

        Returns:
            Formatted response string with citations
        """
        pass

    @property
    @abstractmethod
    def requires_scope_id(self) -> bool:
        """
        Does this KB type require a scope_id parameter?

        Returns:
            True if scope_id required (case_id, user_id, etc.)
            False if no scoping (global KB)
        """
        pass

    @property
    def search_mode(self) -> str:
        """Search strategy for this KB type.

        Returns:
            "vector" for pure vector similarity (default).
            "hybrid" for two-stage retrieval + reranking (vector + keyword
                recall, then multi-signal reranking).
        """
        return "vector"

    @property
    def relevance_threshold(self) -> Optional[float]:
        """Minimum top-chunk score required to invoke synthesis.

        Score scale is cosine similarity, produced by
        :func:`~faultmaven.infrastructure.vector_similarity.cosine_from_chroma_distance`,
        range [-1, 1]. It is NOT ``1 - chroma_distance``: collections here use
        ChromaDB's default ``l2`` space, whose distance is squared-euclidean,
        so that expression yields ``2*cos - 1`` and any absolute floor compared
        against it means roughly double what it appears to (#1072).

        BGE-M3 does not spread over the full range — on this corpus, genuinely
        off-topic queries floor around 0.36-0.48 rather than near 0, so a
        threshold must be derived from a measured distribution of on- and
        off-topic queries, not reasoned from orthogonality. See
        ``UnifiedKBConfig.relevance_threshold`` for a worked example.

        Returns:
            Float in [0, 1] — if no chunk's score reaches this, the tool
                reports that the search returned nothing close enough to
                answer from, without calling the synthesis LLM. It does NOT
                report that the KB lacks coverage: a similarity score is not
                evidence about what the KB contains, and saying otherwise
                hands the model a false claim about its own knowledge base
                (#1072). Prevents grounding answers in chunks that merely
                share vocabulary with the query.
            None — disable the check (always synthesize). Use for stores
                where returning the closest available content is always
                desirable (e.g. case evidence for forensic analysis).
        """
        return None

    @property
    def answer_char_allowance(self) -> Optional[int]:
        """Characters this KB's answer is TOLD it has, or ``None`` to say nothing.

        Not every KB sits behind the same downstream ceiling, so this is a
        per-config fact rather than a property of the synthesis prompt. The
        unified KB is relayed through ``MilestoneEngine._format_tool_result``'s
        ``kb_qa`` branch, which wraps the answer in relay instructions and then
        elides its middle to fit ``TOOL_RESULT_MAX_CHARS`` -- so an answer there
        has a real allowance worth stating, and #1088 measured what happens
        without it. Case evidence takes a different path: no wrapper, no elide,
        a plain head-first cut at the full cap. Stating the unified KB's number
        there would be telling that answer something untrue about its own
        pipeline, so the default is to say nothing.

        Returns:
            Character allowance to state in the synthesis prompt, or None.
        """
        return None

    @property
    def declares_used_chunks(self) -> bool:
        """Whether the synthesiser is asked which chunks its answer drew on.

        For a KB whose documents cover many subjects: a chunk near the
        question can be about another one, and its title listed as a source
        tells the user it supports the answer (#3650). Case evidence is all
        about the one case, so the default does not ask.
        """
        return False

    @property
    @abstractmethod
    def empty_result_message(self) -> str:
        """Message for a search that ran successfully and matched nothing.

        Abstract on purpose. This text is the tool's claim about what the
        store holds, so each KB must state its own — the previous shared
        default emitted case-evidence causes ("no files have been uploaded to
        this case") for knowledge-base queries, naming a cause for a subsystem
        the query never touched (#943).

        It may only describe an EMPTY store. It must never explain a failure:
        a search that could not run raises ``KnowledgeBaseError`` and never
        reaches this path.
        """
        pass

    @property
    @abstractmethod
    def cache_ttl(self) -> int:
        """
        Cache duration in seconds for this KB type.

        Returns:
            TTL in seconds (e.g., 3600 for 1 hour, 86400 for 24 hours)
        """
        pass

    @property
    @abstractmethod
    def system_prompt(self) -> str:
        """
        Synthesis LLM system prompt for this KB type.

        Returns:
            System prompt string defining synthesis style
            (e.g., forensic, procedural, educational)
        """
        pass
