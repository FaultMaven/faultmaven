"""The engine's own knowledge-base search, for a turn whose model has none.

A turn that gives the model no ``kb_qa`` (the single shot of
``_route_toolless_turn_single_shot``, or a provider that cannot call tools)
cannot look a runbook up, and someone who only types, in Slack for example,
would never be shown one. So the engine runs the same tool with the case's
current problem statement, and the best section goes into that prompt
(``core/investigation/kb_prompt.py``). It is on trial: it stays only if
comparing cases with and without it shows a gain.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from faultmaven.core.investigation.kb_prompt import PromptSection
from faultmaven.exceptions import RawModelContentRefused
from faultmaven.modules.case.contracts import Case, CaseState
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)

#: A statement is cut here: a long one dilutes the search.
STATEMENT_QUERY_MAX_CHARS = 300


def statement_query(case: Case) -> str:
    """What the engine searches with: the confirmed problem statement, and in
    INQUIRY the proposed one. ``""``, no search, before there is one and on a
    closed case.

    Never what the user typed. Measured over the 84 stored cases of three
    simulator scenarios the shipped pack covers (2026-11-14, the real hybrid
    path), a first message searched as written put on-topic sections in 1-15%
    of the entries it showed, and in 66 cases every one was off topic: a raw
    description carries timestamps, counts and service names that outweigh the
    symptom. The proposed statement put on-topic sections in 20-62%.
    """
    if case.state == CaseState.INQUIRY:
        statement = getattr(case.inquiry, "proposed_problem_statement", None)
    elif case.state == CaseState.INVESTIGATING:
        statement = case.description
    else:
        statement = None
    return " ".join((statement or "").split())[:STATEMENT_QUERY_MAX_CHARS]


async def search_for_toolless_turn(
    tools: Any, case: Case, context: Any
) -> Optional[PromptSection]:
    """The best section ``kb_qa`` finds for the case's problem statement, or
    ``None``: no statement, no knowledge base, nothing close enough, or a search
    that failed.

    ``tools`` is the engine's tool registry and ``context`` the turn's
    ``ToolContext``, so the scope (the driver's knowledge), the admission check
    and the score floor are the tool's own. Never raises for a failed search: a
    runbook that could not be fetched must not fail the turn.
    """
    query = statement_query(case)
    if not query or all(tool.name != "kb_qa" for tool in tools.get_all_tools()):
        return None
    citations = context.kb_citations
    try:
        result = await tools.execute_tool("kb_qa", {"question": query}, context)
    except RawModelContentRefused:
        raise
    except Exception as exc:
        logger.warning(
            "Runbook search for a turn without tools failed for case %s: %s",
            case.case_id,
            exception_log_name(exc),
        )
        return None
    best = citations.best_shown()
    if not result.success or best is None:
        return None
    from faultmaven.modules.agent.tools.kb_sections import section_text

    section_id, chunk = best
    return PromptSection(section_id, section_text(section_id, chunk), chunk)
