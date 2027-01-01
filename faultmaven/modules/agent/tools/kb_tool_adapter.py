"""The knowledge-base and case-evidence search tools of the investigation loop.

- KBToolAdapter (``kb_qa``): runbook sections, from every scope the case
  driver can access
- CaseEvidenceQAAdapter (``case_evidence_search``): answers written from the
  case's own indexed evidence
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional, Sequence

from faultmaven.core.investigation.kb_question import section_heading, section_key
from faultmaven.exceptions import RawModelContentRefused
from faultmaven.infrastructure.knowledge.knowledge_vector_store import KB_COLLECTION
from faultmaven.models.interfaces import (
    KB_QUERY_MAX_CHARS,
    AdmitParents,
    IKnowledgeVectorStore,
    ToolResult,
    require_admit,
)
from faultmaven.modules.agent.tools.base import AgentTool, ToolContext, tool_failure
from faultmaven.modules.agent.tools.kb_configs.case_evidence_config import (
    CaseEvidenceConfig,
)
from faultmaven.modules.agent.tools.kb_sections import render_one, render_sections
from faultmaven.modules.agent.tools.search_file_tool import (
    format_searchable_alternatives,
)
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)

#: How many sections one ``kb_qa`` search asks for.
KB_QA_SECTIONS = 5


class KBToolAdapter(AgentTool):
    """``kb_qa``: the knowledge base's runbook sections, for the model to read.

    One hybrid search under the case's scope filter from ``ToolContext`` (the
    case driver's knowledge, #1919), never under anything the model supplies.
    It returns the sections themselves (``kb_sections.py``); no model writes an
    answer from them. A section it lists without showing is read with
    ``section``, from what this turn's searches, or ``find_used``, found: the
    scope filter and the admission check already passed it.

    ``admit`` is the knowledge module's admission check, bound when the
    adapter is built (``_create_investigation_tools``): every search the tool
    runs serves only chunks whose parent has a complete, published row
    (#2397). Required, and refused when not callable, so a ``kb_qa`` that
    could skip the check cannot be built.
    """

    def __init__(self, vector_store: IKnowledgeVectorStore, *, admit: AdmitParents):
        require_admit(admit, reader="KBToolAdapter")
        self._vector_store = vector_store
        self._admit = admit

    @property
    def name(self) -> str:
        return "kb_qa"

    @property
    def description(self) -> str:
        return (
            "Search the knowledge base for runbooks, best practices, and documented "
            "procedures. Returns the sections that match best, from all sources you "
            "have access to: global documentation, your personal runbooks, and your "
            "team's shared procedures."
        )

    @property
    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": (
                        "What to search for: a focused question about "
                        "troubleshooting, best practices, procedures, or known "
                        f"solutions. At most {KB_QUERY_MAX_CHARS} characters."
                    ),
                },
                "section": {
                    "type": "string",
                    "description": (
                        "Instead of a question: the id of a section an earlier "
                        "result of this turn listed without showing it, or one "
                        "the prompt lists as used by an earlier reply."
                    ),
                },
            },
            "required": [],
        }

    def validate_params(self, params: Dict[str, Any]) -> Optional[str]:
        """A null parameter is one not given: both are optional, and a model
        fills the one it does not use with null."""
        given = {name: value for name, value in params.items() if value is not None}
        return super().validate_params(given)

    async def execute_with_context(
        self,
        params: Dict[str, Any],
        context: ToolContext,
    ) -> ToolResult:
        citations = context.kb_citations
        question = str(params.get("question") or "").strip()
        section_id = str(params.get("section") or "").strip().strip("[]")
        chunk = citations.section(section_id)
        if section_id and (chunk is not None or not question):
            if chunk is None:
                return ToolResult(
                    success=False,
                    data=None,
                    error=(
                        "This turn lists no section with that id. "
                        "Search with `question`."
                    ),
                )
            citations.show([section_id])
            logger.info(
                "kb_qa section read: used_earlier=%s", section_id in citations.pointers
            )
            return ToolResult(success=True, data=render_one(section_id, chunk))

        if not question:
            return ToolResult(success=False, data=None, error="No question provided")

        if len(question) > KB_QUERY_MAX_CHARS:
            # Refused before any call: the store would refuse it too, and the
            # generic arm below would call that a retrieval failure (#3116 B1).
            return ToolResult(
                success=False,
                data=None,
                error=(
                    f"Knowledge base query not run: the question is "
                    f"{len(question)} characters and the limit is "
                    f"{KB_QUERY_MAX_CHARS}. Ask one focused question (a symptom, "
                    "an error message, a component), not pasted output. This "
                    "says nothing about what the knowledge base holds."
                ),
            )

        if context.kb_scope_filter is None:
            # No scope was resolved for this case. Searching anyway would need a
            # scope invented here, and the only safe one to invent is narrower
            # than the case's — the same silent narrowing the model would then
            # read as "the KB holds nothing on this". Refuse, and say so.
            return ToolResult(
                success=False,
                data=None,
                error=(
                    "Knowledge base query refused: no retrieval scope was "
                    "resolved for this case. This is a retrieval failure, not a "
                    "statement about the knowledge base's contents — draw no "
                    "conclusion about what it holds."
                ),
            )

        try:
            chunks = await self._vector_store.hybrid_search(
                collection_name=KB_COLLECTION,
                query=question,
                k=KB_QA_SECTIONS,
                where=context.kb_scope_filter,
                admit=self._admit,
            )
            citations.searches += 1
            data, shown = render_sections(citations.number(chunks))
            citations.show(shown)
            logger.info(
                "kb_qa search: question_len=%d found=%d shown=%d",
                len(question),
                len(chunks),
                len(shown),
            )
            return ToolResult(success=True, data=data, error=None)
        except RawModelContentRefused:
            # A refusal is a programming error, never a fallback (#1998).
            raise
        except Exception as e:
            logger.error(f"KB query failed: {exception_log_name(e)}")
            # Report the failure, and ONLY the failure: a failed query
            # establishes nothing about what the knowledge base holds (#943).
            return tool_failure(
                "Knowledge base query failed",
                e,
                guidance=(
                    "This is a retrieval failure, not a statement about the "
                    "knowledge base's contents — draw no conclusion about what "
                    "it holds."
                ),
            )

    async def find_used(
        self, references: Sequence[tuple[str, str]], context: ToolContext
    ) -> list[tuple[str, dict[str, Any]]]:
        """The sections earlier replies used, as the knowledge base holds them
        now, with this turn's ids: ``section`` then reads one whole.

        ``references`` are document id and stored excerpt. A section is found
        by the opening of its text, and after an edit by its heading, when only
        one section has it. One the
        case's scope or the admission check refuses, or that is gone, is left
        out. Called by the engine, never by the model.
        """
        if context.kb_scope_filter is None:
            return []
        chunks = await self._vector_store.read_documents(
            sorted({document_id for document_id, _ in references}),
            where=context.kb_scope_filter,
            admit=self._admit,
        )
        found = []
        for document_id, excerpt in references:
            own = [c for c in chunks if _parent(c) == document_id]
            key, heading = section_key(document_id, excerpt), section_heading(excerpt)
            same = [c for c in own if section_key(document_id, c["content"]) == key]
            if not same and heading:
                same = [c for c in own if section_heading(c["content"]) == heading]
                if len(same) > 1:
                    continue  # no telling which of them the reply used
            match = same[0] if same else None
            if match is not None and match not in found:
                found.append(match)
        listed = context.kb_citations.number(found)
        context.kb_citations.pointers = frozenset(i for i, _ in listed)
        return listed


def _parent(chunk: dict[str, Any]) -> str:
    return str((chunk.get("metadata") or {}).get("parent_document_id") or "")


class CaseEvidenceQAAdapter(AgentTool):
    """Adapter: AnswerFromCaseEvidence -> AgentTool interface.

    Semantic search over vectorized case evidence. Available after
    auto-vectorization indexes large evidence files into the vector DB.
    Queries are scoped to the current case.
    """

    def __init__(self, wrapped_tool: Any):
        self._wrapped = wrapped_tool

    @property
    def name(self) -> str:
        return "case_evidence_search"

    @property
    def description(self) -> str:
        return (
            "Semantic search over vectorized case evidence files. Use this tool "
            "when keyword search (search_file) returns no results — this tool "
            "finds content by meaning rather than exact keyword matches. "
            "Only works on files that have been indexed for semantic search."
        )

    @property
    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": (
                        "A natural language question about the evidence content. "
                        "E.g., 'what tasks is the executor running?' or "
                        "'are there any memory-related operations?' At most "
                        f"{KB_QUERY_MAX_CHARS} characters."
                    ),
                },
            },
            "required": ["question"],
        }

    @staticmethod
    def _empty_result(context: ToolContext) -> str:
        """What an empty search tells the model on THIS turn (#1977).

        ``search_file`` is named, with the case's files it reads, only when the
        turn offers it (``context.given_tools``) and the case is in hand to list
        them from; otherwise no tool is named. Built on every call but shown
        only for a search that ran and matched nothing.
        """
        case = context.in_memory_case
        if "search_file" not in context.given_tools or case is None:
            return CaseEvidenceConfig().empty_result_for(search_file_offered=False)
        return CaseEvidenceConfig().empty_result_for(
            search_file_offered=True,
            readable_files=format_searchable_alternatives(
                getattr(case, "evidence", None) or [], "", case
            ),
        )

    async def execute_with_context(
        self,
        params: Dict[str, Any],
        context: ToolContext,
    ) -> ToolResult:
        question = params.get("question", "").strip()
        if not question:
            return ToolResult(success=False, data=None, error="No question provided")

        if len(question) > KB_QUERY_MAX_CHARS:
            # Refused before any call, in kb_qa's words: it would be sanitized
            # and embedded whole (#3116 B5b).
            return ToolResult(
                success=False,
                data=None,
                error=(
                    f"Case evidence search not run: the question is "
                    f"{len(question)} characters and the limit is "
                    f"{KB_QUERY_MAX_CHARS}. Ask one focused question (a symptom, "
                    "an error message, a component), not pasted output. This "
                    "says nothing about what the case's evidence holds."
                ),
            )

        try:
            result = await self._wrapped._arun(
                case_id=context.case_id,
                question=question,
                k=5,
                redaction_ctx=context.redaction_ctx,
                empty_result=self._empty_result(context),
            )
            return ToolResult(success=True, data=result, error=None)
        except RawModelContentRefused:
            # A refusal is a programming error, never a fallback (#1998).
            raise
        except Exception as e:
            logger.error(f"Case evidence search failed: {exception_log_name(e)}")
            # Same rule as KBToolAdapter above: a failed search says nothing
            # about whether evidence exists. "may not be vectorized yet" was a
            # guess that reads as a finding about the case (#943).
            return tool_failure(
                "Case evidence search failed",
                e,
                guidance=(
                    "This is a retrieval failure, not a statement about what "
                    "evidence exists — draw no conclusion about the case's "
                    "evidence."
                ),
            )
