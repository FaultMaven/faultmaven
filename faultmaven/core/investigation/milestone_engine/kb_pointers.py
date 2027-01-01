"""Pointers to the runbook sections earlier replies drew on.

A reply's conversation history keeps its words for a few turns, never the
section it used, so a fix carried out over several turns outlives its steps. A
turn that gives the model ``kb_qa`` therefore lists the last sections replies
declared, by title and heading, each with an id the model reads the section
with. The text is not shown again: nobody asked for it on this turn, and the
prompt has little room (``core/investigation/kb_prompt.py``).

The references are the ``sources`` the assistant rows store. Each is found
again in the knowledge base as it is now, for the case's current driver, so an
edit, a deletion or a hand-off is respected before a title enters a prompt.
"""

from __future__ import annotations

import logging
from typing import Any

from faultmaven.core.investigation.kb_prompt import PromptSection
from faultmaven.core.investigation.kb_question import (
    KB_QA_TRIGGER,
    KB_STATEMENT_TRIGGER,
    section_key,
)
from faultmaven.exceptions import RawModelContentRefused
from faultmaven.modules.case.contracts import (
    MESSAGE_METADATA_KB_SOURCES,
    Case,
    CaseState,
)
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)

#: How many sections a prompt points to: the most recently used ones.
MAX_POINTERS = 2


def used_sections(case: Case) -> list[tuple[str, str]]:
    """The sections earlier replies say they used, newest first and each once,
    as document id and stored excerpt.

    What a question about the knowledge base was shown is left out: no reply
    declared it. So is every row of a closed case.
    """
    if case.state not in (CaseState.INQUIRY, CaseState.INVESTIGATING):
        return []
    used: dict[tuple[str, str], tuple[str, str]] = {}
    for message in reversed(case.messages or []):
        stored = (message.get("metadata") or {}).get(MESSAGE_METADATA_KB_SOURCES)
        for source in stored if isinstance(stored, list) else []:
            # A repaired row can hold anything, and is read on every later turn.
            metadata = source.get("metadata") if isinstance(source, dict) else None
            if not isinstance(metadata, dict):
                continue
            document_id = metadata.get("document_id")
            declared = metadata.get("trigger") in (KB_QA_TRIGGER, KB_STATEMENT_TRIGGER)
            if declared and document_id:
                excerpt = str(source.get("content") or "")
                key = section_key(document_id, excerpt)
                used.setdefault(key, (str(document_id), excerpt))
        if len(used) >= MAX_POINTERS:
            break
    return list(used.values())[:MAX_POINTERS]


async def find_pointers(
    tools: Any, references: list[tuple[str, str]], context: Any
) -> list[PromptSection]:
    """``references`` as the prompt lists them, less those the current driver
    cannot read now. Never raises for a failed read: a pointer must not fail
    the turn."""
    from faultmaven.modules.agent.tools.kb_sections import section_label

    kb_qa = next(tool for tool in tools.get_all_tools() if tool.name == "kb_qa")
    try:
        found = await kb_qa.find_used(references, context)
    except RawModelContentRefused:
        raise
    except Exception as exc:
        logger.warning(
            "Runbook sections used earlier could not be read: %s",
            exception_log_name(exc),
        )
        return []
    logger.info("runbook pointers: used=%d listed=%d", len(references), len(found))
    return [
        PromptSection(section_id, section_label(section_id, chunk), None)
        for section_id, chunk in found
    ]
