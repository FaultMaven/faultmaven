"""The case-to-runbook source, the text a resolved case gives the conversion
model, held to ``CASE_SOURCE_MAX_CHARS`` before redaction (#3116 B5b)."""

import logging
from itertools import accumulate

from faultmaven.modules.knowledge.domain.models.conversion import (
    CaseConversionRequest,
    ConversionErrorCode,
)
from faultmaven.modules.knowledge.domain.services.conversion_service.errors import (
    ConversionRejectedError,
)

logger = logging.getLogger(__name__)

#: The most case material the source holds, in characters, a cut source's
#: marker line outside it (ruled on #3116, 2026-11-29).
CASE_SOURCE_MAX_CHARS = 100_000
CASE_SOURCE_CUT_LINE = (
    f"[case material cut at the {CASE_SOURCE_MAX_CHARS:,}-character limit]"
)

_SOLUTIONS = "SOLUTIONS:\n"
_HYPOTHESES = "VALIDATED HYPOTHESES: "
_EVIDENCE = "KEY EVIDENCE:\n"
_REASONING = "\nReasoning: "
_BRIEFS = "\n\nKey evidence:\n"


def _head(request: CaseConversionRequest) -> str:
    parts = [f"CASE TITLE: {request.title}"]
    if request.description:
        parts.append(f"PROBLEM: {request.description}")
    if request.root_cause:
        parts.append(f"ROOT CAUSE: {request.root_cause}")
    if request.root_cause_conditions:
        # Co-necessary with the cause above, not optional extras (#1096):
        # the runbook's Cause must record every condition the problem
        # required, or the next investigator reads a one-factor cause.
        conditions = "\n".join(f"- {c}" for c in request.root_cause_conditions)
        parts.append(f"CONDITIONS THE CAUSE ALSO REQUIRED:\n{conditions}")
    if request.root_cause_mechanism:
        parts.append(f"CAUSAL MECHANISM: {request.root_cause_mechanism}")
    return "\n\n".join(parts)


def _text(request, head, proposed, briefs, hypotheses, reasoning) -> str:
    parts = [head]
    # Each block is outcome-tagged (applied vs proposed) by
    # CaseConversionRequest.from_case, which also drops superseded/failed
    # attempts. A neutral header keeps that per-block outcome authoritative
    # instead of asserting every listed fix was applied.
    if solutions := request.applied_solutions + proposed:
        parts.append(_SOLUTIONS + "\n\n".join(solutions))
    if hypotheses:
        parts.append(_HYPOTHESES + hypotheses)
    evidence = request.working_conclusion
    if reasoning:
        evidence += _REASONING + reasoning
    if briefs:
        evidence += _BRIEFS + "\n".join(f"- {b}" for b in briefs)
    if evidence:
        parts.append(_EVIDENCE + evidence)
    return "\n\n".join(parts)


def case_source_text(request: CaseConversionRequest) -> str:
    """The case's source: whole within ``CASE_SOURCE_MAX_CHARS``; over it,
    whole parts cut until it fits (proposed solution blocks, then evidence
    briefs, each last first; then the validated hypotheses; then the working
    conclusion's reasoning), then ``CASE_SOURCE_CUT_LINE`` added after it, with
    a WARNING. Lengths are summed, not re-joined, so the cut is linear.

    Raises:
        ConversionRejectedError: ``CASE_SOURCE_TOO_LONG``: the parts never cut
            (the head, the applied blocks, the working conclusion's statement)
            are over the limit alone.
    """
    head = _head(request)
    proposed, briefs = request.proposed_solutions, request.evidence_briefs
    hypotheses = request.hypotheses_summary
    reasoning = request.working_conclusion_reasoning
    applied = len(request.applied_solutions)
    applied_chars = sum(map(len, request.applied_solutions))
    proposed_chars = [0, *accumulate(map(len, proposed))]
    brief_chars = [0, *accumulate(len(b) + 3 for b in briefs)]  # "- ", "\n"

    def length(p: int, b: int, h: bool, r: bool) -> int:
        """``len(_text(...))`` keeping ``p`` proposed blocks and ``b`` briefs."""
        size = len(head)
        if blocks := applied + p:
            size += 2 + len(_SOLUTIONS) + applied_chars + proposed_chars[p]
            size += 2 * (blocks - 1)
        if h and hypotheses:
            size += 2 + len(_HYPOTHESES) + len(hypotheses)
        evidence = len(request.working_conclusion)
        if r and reasoning:
            evidence += len(_REASONING) + len(reasoning)
        if b:
            evidence += len(_BRIEFS) + brief_chars[b] - 1
        return size + (2 + len(_EVIDENCE) + evidence if evidence else 0)

    p, b, h, r = len(proposed), len(briefs), True, True
    full = length(p, b, h, r)
    if full <= CASE_SOURCE_MAX_CHARS:
        return _text(request, head, proposed, briefs, hypotheses, reasoning)
    while p and length(p, b, h, r) > CASE_SOURCE_MAX_CHARS:
        p -= 1
    while b and length(p, b, h, r) > CASE_SOURCE_MAX_CHARS:
        b -= 1
    h = length(p, b, h, r) <= CASE_SOURCE_MAX_CHARS
    r = length(p, b, h, r) <= CASE_SOURCE_MAX_CHARS
    size = length(p, b, h, r)
    if size > CASE_SOURCE_MAX_CHARS:
        raise ConversionRejectedError(
            f"Not converted: this case's problem, cause and applied fixes are "
            f"{size:,} characters, over the {CASE_SOURCE_MAX_CHARS:,}-character "
            "limit for a runbook source.",
            # A plain str, so exception_log_name writes it on the log line.
            error_code=ConversionErrorCode.CASE_SOURCE_TOO_LONG.value,
        )
    logger.warning(
        f"Case {request.case_id}'s runbook source cut from {full} to {size} "
        f"characters, the limit {CASE_SOURCE_MAX_CHARS}",
        extra={"case_id": request.case_id},
    )
    kept = _text(
        request, head, proposed[:p], briefs[:b], h and hypotheses, r and reasoning
    )
    return f"{kept}\n\n{CASE_SOURCE_CUT_LINE}"
