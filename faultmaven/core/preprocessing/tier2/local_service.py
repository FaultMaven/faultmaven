"""
LocalTier2Service — the deep-analysis ("interpreted search") service.

The one implementation behind the agent's ``deep_analysis`` tool, built by the
container when ``DEEP_ANALYSIS_BACKEND=local``. Reads the raw file from file
storage, finds relevant sections via single-pass keyword search (ANY-match, no
Pass-2 fallback), then sends them to the LLM router for interpretation — so
the call is routed and metered like every other LLM call, and its prompt passes
the turn's case redaction first (#1956).

Design Reference:
    docs/architecture/data-processing/data-preprocessing-design-specification.md §4
"""

import logging
import time
from typing import Any, List

from faultmaven.core.preprocessing.models import (
    AnalysisContext,
    DataExcerpt,
    DeepAnalysisResult,
    UnifiedDataType,
)
from faultmaven.exceptions import RawModelContentRefused
from faultmaven.infrastructure.llm.dispatch import (
    route_model_call,
)
from faultmaven.infrastructure.llm.truncation import (
    annotate_if_truncated,
    generate_with_truncation_retry,
)
from faultmaven.infrastructure.security.model_content import case_redacted_messages
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)

#: The most distinct query words ``_find_relevant_sections`` searches for, and
#: their most characters in all: each line's substring test grows with the
#: words' length. 128 is ``search_file``'s keyword query limit, measured for
#: the same test (#3116 B6).
DEEP_ANALYSIS_MAX_KEYWORDS = 32
DEEP_ANALYSIS_MAX_KEYWORD_CHARS = 128


class LocalTier2Service:
    """Deep analysis over a stored file through the LLM router."""

    def __init__(
        self,
        llm_client: Any,
        storage_service: Any,
        context_lines: int = 20,
        max_excerpts: int = 5,
        max_tokens: int = 2000,
    ):
        self.llm_client = llm_client
        self.storage_service = storage_service
        self.context_lines = context_lines
        self.max_excerpts = max_excerpts
        self.max_tokens = max_tokens

    async def analyze(
        self,
        file_ref: str,
        context: AnalysisContext,
        data_type: UnifiedDataType,
        *,
        question: str,
        search_text: str,
        redaction_ctx: Any,
    ) -> DeepAnalysisResult:
        """Interpret the file's sections relevant to ``question``.

        ``question`` is the query as the calling model sent it, and the only
        form written into the prompt. ``search_text`` is the same query with
        its hidden addresses turned back (``CaseRedactionContext.release``): it
        only finds the sections.

        ``redaction_ctx`` is the turn's case redaction context (#1956): the
        sections are raw file content, and the prompt goes through it before
        it is sent, so the values it redacts enter the case registry. A
        redaction failure propagates (the tool reports it); nothing is sent.
        """
        start_time = time.time()

        # Read raw file from local filesystem (no staging needed).
        # Method name must match FileStorageService.retrieve_file — the
        # only `retrieve` symbol on that class. SearchFileTool already
        # uses the correct name; this path was on a stale API contract.
        raw_content = await self.storage_service.retrieve_file(file_ref)
        if isinstance(raw_content, bytes):
            raw_content = raw_content.decode("utf-8", errors="replace")

        # Use keyword search to narrow down relevant sections
        relevant_sections = self._find_relevant_sections(raw_content, search_text)

        # Build prompt and send to local LLM
        prompt = self._build_analysis_prompt(
            question, relevant_sections, context, data_type
        )

        messages = await case_redacted_messages(
            [{"role": "user", "content": prompt}], redaction_ctx
        )

        tokens_used = 0
        try:

            async def _analyze(cap: int):
                return await route_model_call(
                    self.llm_client,
                    messages=messages,
                    max_tokens=cap,
                    case_id=redaction_ctx.case_id,
                )

            response = await generate_with_truncation_retry(
                _analyze,
                max_tokens=self.max_tokens,
                ceiling=self.max_tokens * 2,
                label="tier-2 deep analysis",
            )
            # ``llm_client`` is an ILLMProvider — the router, per
            # ``create_deep_analysis_service`` — so ``route`` returns an
            # ``LLMResponse``. This used to hedge with
            # ``hasattr(response, "content") else str(response)``, tolerating a
            # bare string the DI cannot actually produce. The hedge is gone
            # because the contract is now stated (``ILLMProvider.route ->
            # LLMResponse``) and because a response-level signal cannot be read
            # off a stand-in that only pretends to be one; anything genuinely
            # unexpected still lands in the except below and degrades to raw
            # excerpts rather than failing the turn (#1094).
            answer = response.content
            # The consumer of this answer is the investigation engine — another
            # LLM, which will otherwise read a sentence that stops mid-clause as
            # the whole of what the evidence says. Annotate rather than refuse:
            # partial analysis of a log file still carries the excerpts, which
            # are attached below regardless.
            answer = annotate_if_truncated(answer, response)
            tokens_used = getattr(response, "tokens_used", 0)
        except RawModelContentRefused:
            # A refusal is a programming error, never a fallback (#1998).
            raise
        except Exception as e:
            logger.error(f"Local LLM analysis failed: {exception_log_name(e)}")
            answer = f"LLM analysis failed. Raw excerpts below:\n\n" + "\n---\n".join(
                s["text"][:500] for s in relevant_sections
            )

        processing_time_ms = int((time.time() - start_time) * 1000)

        return DeepAnalysisResult(
            answer=answer,
            excerpts=[
                DataExcerpt(
                    content=s["text"],
                    line_start=s["start"],
                    line_end=s["end"],
                )
                for s in relevant_sections
            ],
            confidence=0.6 if relevant_sections else 0.2,
            tokens_used=tokens_used,
            processing_time_ms=processing_time_ms,
            backend_used="local_llm",
        )

    def _find_relevant_sections(self, content: str, search_text: str) -> List[dict]:
        """The first ``max_excerpts`` sections of ``content`` around a line
        holding any of ``search_text``'s words of three or more characters, as
        ``{"text", "start", "end"}`` (1-based, inclusive lines).

        Distinct words are taken in order while they number at most
        ``DEEP_ANALYSIS_MAX_KEYWORDS`` and hold at most
        ``DEEP_ANALYSIS_MAX_KEYWORD_CHARS`` characters in all; the rest are
        ignored, not refused, since the question reaches the model whole. So the
        cost is linear in the content.

        Each line's window spans ``context_lines`` either side and extends an
        overlapping section, whose text is its first window of the greatest
        joined length, a running sum as windows only move forward (#3116).
        """
        lines = content.split("\n")
        keywords: list[str] = []
        chars = 0
        for kw in dict.fromkeys(w.lower() for w in search_text.split() if len(w) > 2):
            chars += len(kw)
            if len(keywords) == DEEP_ANALYSIS_MAX_KEYWORDS or (
                chars > DEEP_ANALYSIS_MAX_KEYWORD_CHARS
            ):
                break
            keywords.append(kw)
        sections: list[dict] = []
        spans: list[tuple[int, int, int]] = []  # each text's lines and length
        win_start = win_end = win_len = 0  # a running window, joined length + 1

        for i, line in enumerate(lines):
            line_lower = line.lower()
            if not any(kw in line_lower for kw in keywords):
                continue
            start = max(0, i - self.context_lines)
            end = min(len(lines), i + self.context_lines + 1)
            while win_end < end:
                win_len += len(lines[win_end]) + 1
                win_end += 1
            while win_start < start:
                win_len -= len(lines[win_start]) + 1
                win_start += 1
            if sections and start < sections[-1]["end"]:
                if end > sections[-1]["end"]:
                    sections[-1]["end"] = end
                    if win_len > spans[-1][2]:
                        spans[-1] = (start, end, win_len)
                continue
            if len(sections) >= self.max_excerpts:
                break
            sections.append({"start": start + 1, "end": end})
            spans.append((start, end, win_len))

        for section, (start, end, _length) in zip(sections, spans):
            section["text"] = "\n".join(lines[start:end])
        return sections

    @staticmethod
    def _build_analysis_prompt(
        query: str,
        sections: List[dict],
        context: AnalysisContext,
        data_type: UnifiedDataType,
    ) -> str:
        """Build a prompt for the local LLM with query and relevant sections."""
        parts = [
            f"You are analyzing a {data_type.value} file for a troubleshooting investigation.",
        ]

        if context.case_summary:
            parts.append(f"\nCase context: {context.case_summary}")

        if context.active_hypotheses:
            parts.append(
                "\nActive hypotheses:\n"
                + "\n".join(f"- {h}" for h in context.active_hypotheses)
            )

        parts.append(f"\nQuestion: {query}")

        if sections:
            parts.append("\nRelevant sections from the file:")
            for i, s in enumerate(sections, 1):
                parts.append(
                    f"\n--- Section {i} (lines {s['start']}-{s['end']}) ---\n"
                    f"{s['text'][:2000]}"
                )

        parts.append(
            "\nProvide a concise analysis answering the question. "
            "Reference specific line numbers when possible."
        )

        return "\n".join(parts)
