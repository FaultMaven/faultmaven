"""KB Tool Adapters for Investigation DA Loop

Wraps DocumentQATool-based KB tools into the AgentTool interface so they
can participate in the investigation pipeline's directed analysis tool loop.

Two adapters:
- KBToolAdapter: unified KB search (every scope the case driver can access)
- CaseEvidenceQAAdapter: case-specific evidence forensic search
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from faultmaven.core.investigation.kb_tool_citations import kb_qa_entry
from faultmaven.exceptions import RawModelContentRefused
from faultmaven.models.interfaces import (
    KB_QUERY_MAX_CHARS,
    AdmitParents,
    ToolResult,
    require_admit,
)
from faultmaven.modules.agent.tools.base import AgentTool, ToolContext, tool_failure
from faultmaven.modules.agent.tools.kb_configs.case_evidence_config import (
    CaseEvidenceConfig,
)
from faultmaven.modules.agent.tools.search_file_tool import (
    format_searchable_alternatives,
)
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)


class KBToolAdapter(AgentTool):
    """Adapter: AnswerFromKB -> AgentTool interface.

    Queries the knowledge base for runbooks, best practices, and documented
    procedures, under the case's scope filter from ``ToolContext`` (the case
    driver's knowledge, #1919). Never under anything the model supplies: the
    only parameter is the question.

    ``admit`` is the knowledge module's admission check, bound when the
    adapter is built (``_create_investigation_tools``): every search the tool
    runs serves only chunks whose parent has a complete, published row
    (#2397). Required, and refused when not callable, so a ``kb_qa`` that
    could skip the check cannot be built.
    """

    def __init__(self, wrapped_tool: Any, *, admit: AdmitParents):
        require_admit(admit, reader="KBToolAdapter")
        self._wrapped = wrapped_tool
        self._admit = admit

    @property
    def name(self) -> str:
        return "kb_qa"

    @property
    def description(self) -> str:
        return (
            "Search the knowledge base for runbooks, best practices, and documented "
            "procedures. Returns the most relevant results from all sources you have "
            "access to: global documentation, your personal runbooks, and your team's "
            "shared procedures."
        )

    @property
    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": (
                        "A focused question about troubleshooting, best practices, "
                        "procedures, or known solutions. At most "
                        f"{KB_QUERY_MAX_CHARS} characters."
                    ),
                },
            },
            "required": ["question"],
        }

    async def execute_with_context(
        self,
        params: Dict[str, Any],
        context: ToolContext,
    ) -> ToolResult:
        question = params.get("question", "").strip()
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
            result, cited = await self._wrapped.answer(
                question=question,
                scope_filter=context.kb_scope_filter,
                k=5,
                redaction_ctx=context.redaction_ctx,
                admit=self._admit,
            )
            # Cited in the turn's ``sources`` once the reply that saw them is
            # the turn's (``kb_tool_citations.py``).
            context.kb_citations.add(
                [entry for entry in map(kb_qa_entry, cited) if entry is not None]
            )
            return ToolResult(success=True, data=result, error=None)
        except RawModelContentRefused:
            # A refusal is a programming error, never a fallback (#1998).
            raise
        except Exception as e:
            logger.error(f"KB query failed: {exception_log_name(e)}")
            # Report the failure, and ONLY the failure. The previous text
            # ("The KB may not be populated yet") guessed at a cause the
            # adapter cannot know, turning an infrastructure fault into a
            # claim about the KB's contents — the model would then reason
            # from "the KB is empty" (#943). A failed query establishes
            # nothing about what the knowledge base holds.
            return tool_failure(
                "Knowledge base query failed",
                e,
                guidance=(
                    "This is a retrieval failure, not a statement about the "
                    "knowledge base's contents — draw no conclusion about what "
                    "it holds."
                ),
            )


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
