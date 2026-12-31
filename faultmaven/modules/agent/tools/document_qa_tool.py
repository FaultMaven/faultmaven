"""Answers written from a store's documents by the synthesis model.

``DocumentQATool`` is the base of the tool behind ``case_evidence_search``; what
is particular to a store is in its ``KBConfig``. ``kb_qa`` does not use it: it
returns runbook sections unwritten (``kb_sections.py``).
"""

import logging
from typing import Any, Dict, Optional

from faultmaven.config.role_routing import resolve_role
from faultmaven.config.settings import get_settings
from faultmaven.infrastructure.llm.dispatch import route_model_call
from faultmaven.infrastructure.llm.providers.base import ReasoningIntent
from faultmaven.infrastructure.llm.router import LLMRouter
from faultmaven.infrastructure.llm.truncation import (
    annotate_if_truncated,
    generate_with_truncation_retry,
)
from faultmaven.infrastructure.persistence.case_vector_store import CaseVectorStore
from faultmaven.infrastructure.security.model_content import case_redacted_messages
from faultmaven.modules.agent.tools.kb_config import KBConfig

logger = logging.getLogger(__name__)

# Output budget for one synthesis answer: about what the tool loop's cap on a
# result (``TOOL_RESULT_MAX_CHARS``, 8,000 characters) lets through at the 3.9
# to 4.1 characters a token measured on real answers. Raise the two together:
# text past the cap is generated and then cut. ``test_synthesis_budget.py``
# holds them in agreement.
SYNTHESIS_MAX_TOKENS = 2000

# What the one truncation retry may raise it to (#1094). It recovers an answer
# that hidden reasoning, billed against the same budget, left cut short; it is
# not for longer answers. At or below the budget it would remove the retry.
SYNTHESIS_MAX_TOKENS_CEILING = SYNTHESIS_MAX_TOKENS * 2


class DocumentQATool:
    """
    KB-neutral stateless document Q&A tool.

    Works with ANY knowledge base type via injected KBConfig strategy.
    All KB-specific logic delegated to config - NO hardcoded KB types.

    Design principles:
    - Stateless: Returns factual answers, no investigation context
    - KB-neutral: Works with any KB via strategy pattern
    - Single responsibility: Document retrieval and factual synthesis only
    - Extensible: Add new KB = create config, zero changes here
    """

    name: str = "document_qa"  # Overridden by wrappers
    description: str = "Answer factual questions from documents"

    def __init__(
        self,
        vector_store: CaseVectorStore,
        llm_router: LLMRouter,
        kb_config: KBConfig,
    ):
        """
        Initialize KB-neutral document Q&A tool.

        Args:
            vector_store: The store ``kb_config`` names collections in
            llm_router: LLM router for synthesis calls
            kb_config: KB-specific configuration strategy
        """
        self._vector_store = vector_store
        self._llm_router = llm_router
        self._kb_config = kb_config  # Inject strategy

        logger.debug(f"Initialized DocumentQATool with {kb_config.__class__.__name__}")

    def _run(self, *args, **kwargs):
        """Synchronous run not supported"""
        raise NotImplementedError("Use async _arun instead")

    async def _arun(
        self,
        question: str,
        scope_id: Optional[str] = None,
        k: int = 5,
        *,
        redaction_ctx: Any,
        empty_result: Optional[str] = None,
    ) -> str:
        """
        Answer factual question from documents (KB-neutral).

        Args:
            question: User's question
            scope_id: Scoping identifier (case_id, user_id, etc.) or None
            k: Number of chunks to retrieve
            redaction_ctx: The turn's case redaction context, which the
                synthesis call sends through (#1956)
            empty_result: What to answer when the search ran and matched
                nothing, for a caller that knows more than the KB config (the
                tools this turn offers, the case's files, #1977). ``None``
                answers with the config's own ``empty_result_message``.

        Returns:
            Formatted answer with citations
        """
        logger.info(f"Query: question_len={len(question)}, scope_id: {scope_id}")
        result = await self.answer_question(
            question,
            scope_id,
            k,
            redaction_ctx=redaction_ctx,
            empty_result=empty_result,
        )
        return self._kb_config.format_response(
            result["answer"],
            result["sources"],
            result["chunk_count"],
            result["confidence"],
        )

    async def answer_question(
        self,
        question: str,
        scope_id: Optional[str],
        k: int,
        *,
        redaction_ctx: Any,
        empty_result: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Core Q&A logic (KB-neutral).

        All KB-specific logic delegated to self._kb_config.

        Returns an answer only when one was actually produced. Retrieval and
        synthesis failures propagate rather than being rendered as an answer
        string, so "could not search" stays distinguishable from "searched and
        found nothing" (#943).

        The synthesis messages go through ``redaction_ctx``, the turn's case
        redaction context, before they are sent (#1956). For
        ``case_evidence_search`` the chunks are raw case evidence (files are
        stored raw by design); a value the router's own pass redacts never
        enters the case registry, so its placeholder in this answer could not
        be reversed in the reply the user reads.

        Raises:
            KnowledgeBaseError: Retrieval could not be performed.
            Exception: Whatever the synthesis LLM call raises.
        """

        # Step 1: Get collection name from config (KB-specific)
        collection = self._kb_config.get_collection_name(scope_id)

        logger.debug(f"Querying collection: {collection}, k={k}")

        # Step 2: Retrieve chunks from vector store (same for all KBs).
        #
        # Retrieval failure is NOT caught here. Converting it into an `answer`
        # string is what made an unavailable knowledge base indistinguishable
        # from an empty one: the adapter above stamps success=True on whatever
        # string comes back, so the model was handed infrastructure failure
        # rendered as a substantive finding (#943). Letting it propagate is
        # what lets the adapter report success=False. A store-level fix alone
        # would merge inert against this handler.
        chunks = await self._vector_store.search(
            collection_name=collection, query=question, k=k
        )

        if not chunks:
            logger.info(f"No chunks found in collection: {collection}")
            # Reached ONLY when the search ran and matched nothing — a failed
            # search raised above. The message comes from the KB config so each
            # store states its own truth; this class does not know what
            # collection it just queried and must not guess at a cause.
            return {
                "answer": (
                    empty_result
                    if empty_result is not None
                    else self._kb_config.empty_result_message
                ),
                "sources": [],
                "chunk_count": 0,
                "confidence": 0.0,
                # Every return from this method carries the same keys. A path
                # that omits `truncated` makes the caller's `result["truncated"]`
                # a KeyError on exactly the quiet paths — an empty KB, a weak
                # match — rather than reporting the honest False.
                "truncated": False,
            }

        logger.debug(f"Retrieved {len(chunks)} chunks")

        # Step 3: Build context using config (KB-specific metadata formatting)
        context = self._build_context_from_chunks(chunks)

        # Step 4: Build synthesis prompt using config.
        synthesis_prompt = f"""Answer the following question using ONLY the provided context.

Question: {question}

Context from documents:
{context}

Instructions:
- Answer based strictly on the provided context
- Preserve procedural detail — include full diagnostic steps, commands, and resolution procedures rather than summarizing them
- Cite sources accurately with {self._kb_config.get_citation_format()}
- If information is missing, state that clearly
- Compress only background context, never actionable steps

Answer:"""

        # Step 5: Call synthesis LLM with config's system prompt.
        # Failure propagates for the same reason as retrieval above: a tool
        # that did not answer must not report success (#943).
        # The synthesis model, landed on SYNTHESIS_PROVIDER when one is set
        # (a router used here must accept ``provider_override``).
        route = resolve_role(get_settings().llm, "synthesis")
        logger.debug(f"Calling synthesis LLM: {route.provider}/{route.model}")
        route_kwargs = route.route_kwargs()

        messages = await case_redacted_messages(
            [
                {"role": "system", "content": self._kb_config.system_prompt},
                {"role": "user", "content": synthesis_prompt},
            ],
            redaction_ctx,
        )

        async def _synthesize(cap: int):
            return await route_model_call(
                self._llm_router,
                messages=messages,
                case_id=redaction_ctx.case_id,
                max_tokens=cap,
                temperature=0.3,  # Low temperature for factual accuracy
                # This is grounded transformation of retrieved chunks, not
                # reasoning over candidates — the textbook EXTRACTION case.
                # Declaring it also makes the starvation guard tier-independent:
                # the SHAPE default caps thinking only on the 3.7+ surface, so a
                # synthesis model on an older Gemini tier (the shipped
                # gemini-3.5-flash-lite pin) would otherwise run UNCAPPED on
                # this plain call, with hidden reasoning billing against — and
                # able to starve — the same small budget this path already had
                # to grow a retry for.
                reasoning_intent=ReasoningIntent.EXTRACTION,
                **route_kwargs,
            )

        # Give the answer more room once if the provider says it ran out.
        #
        # This is a READ path, so a cut that survives the retry is returned
        # rather than refused: a partial runbook excerpt is usually still worth
        # something, and failing the tool would destroy that value. What is not
        # acceptable is returning it as if it were whole — the answer went into
        # the case transcript, got cited, and was reasoned over with nothing
        # downstream able to tell "the runbook says only this" from "the answer
        # stopped here" (#1094). The notice makes that distinction travel with
        # the text, to the agent and to the user alike.
        response = await generate_with_truncation_retry(
            _synthesize,
            max_tokens=SYNTHESIS_MAX_TOKENS,
            ceiling=SYNTHESIS_MAX_TOKENS_CEILING,
            label=f"{self._kb_config.__class__.__name__} synthesis",
        )

        answer = annotate_if_truncated(response.content.strip(), response)

        sources = list(
            set(self._kb_config.extract_source_name(c["metadata"]) for c in chunks)
        )

        avg_score = sum(chunk["score"] for chunk in chunks) / len(chunks)

        logger.info(
            f"Generated answer from {len(chunks)} chunks, avg score: {avg_score:.2f}"
        )

        return {
            "answer": answer,
            "sources": sources,
            "chunk_count": len(chunks),
            "confidence": avg_score,
            "truncated": response.is_truncated,
        }

    def _build_context_from_chunks(self, chunks: list) -> str:
        """
        Build context string from chunks (KB-neutral).

        Delegates metadata formatting to KB config.
        """
        context_parts = []

        for i, chunk in enumerate(chunks, 1):
            metadata = chunk.get("metadata", {})
            content = chunk["content"]

            # Delegate metadata formatting to config (KB-specific)
            meta_str = self._kb_config.format_chunk_metadata(metadata, chunk["score"])

            context_parts.append(f"[Chunk {i} - {meta_str}]\n{content}\n")

        return "\n---\n".join(context_parts)

    @property
    def cache_ttl(self) -> int:
        """Get cache TTL from config"""
        return self._kb_config.cache_ttl
