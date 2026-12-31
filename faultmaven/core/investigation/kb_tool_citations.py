"""The runbook sections a reply drew on, cited in the turn's ``sources``.

``kb_qa`` returns sections, and a search also returns some about other
problems, so what it found is not what the reply used (#3650). The reply
declares the ids it drew on (``kb_sections_used``); each that was in front of
it (``KbCitations.in_reply``) becomes an entry of the shape the push and the
question lookup report (``TURN_METADATA_KB_PROMPTED``), with ``trigger``
``kb_qa``. ``sources`` is the only citation: it is checked for each reader,
which a title written into the stored reply is not, so a source line the model
writes is removed.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Iterable, Optional

from faultmaven.core.investigation.kb_question import (
    KB_QA_TRIGGER,
    KB_QUESTION_TRIGGER,
    excerpt_of,
    section_key,
    take_over_pushed,
)

logger = logging.getLogger(__name__)

#: At most this many sections are cited from a turn's kb_qa calls, and this
#: many per runbook: the question lookup's caps, so a turn that calls kb_qa
#: several times on one topic does not flood the list with one runbook.
KB_QA_MAX_ENTRIES = 5
KB_QA_MAX_PER_RUNBOOK = 2


def kb_qa_entry(chunk: Any) -> Optional[dict[str, Any]]:
    """One used section as a reported entry (the push's and lookup's shape), or
    ``None`` for a chunk that cannot be cited: bookkeeping never fails the
    reply."""
    if not isinstance(chunk, dict):
        return None
    metadata = chunk.get("metadata")
    if not isinstance(metadata, dict):
        return None
    content = chunk.get("content")
    score = chunk.get("score")
    return {
        "title": metadata.get("title") or metadata.get("document_title"),
        "parent_document_id": metadata.get("parent_document_id"),
        "summary": excerpt_of(content if isinstance(content, str) else None),
        "score": float(score) if isinstance(score, (int, float)) else None,
        "trigger": KB_QA_TRIGGER,
    }


def _key(entry: dict[str, Any]) -> tuple[str, str]:
    return section_key(entry.get("parent_document_id"), entry.get("summary"))


def add_kb_qa_entries(rendered: list, cited: Iterable[dict[str, Any]]) -> None:
    """Add ``cited`` to the turn's report ``rendered``, each section once, the
    best-scored first, within ``KB_QA_MAX_ENTRIES`` and
    ``KB_QA_MAX_PER_RUNBOOK``.

    A section the question lookup also carries stays the lookup's: it answers
    what the user asked. A section the push carried becomes ``kb_qa``'s: the
    model fetched it to answer this turn, so it is new this turn whatever
    earlier turns showed. Entries without a document id are not citable and
    are left out. Changes ``rendered`` in place: it is the list the engine
    reports.
    """
    lookup = {
        _key(e)
        for e in rendered
        if isinstance(e, dict) and e.get("trigger") == KB_QUESTION_TRIGGER
    }
    added: list[dict[str, Any]] = []
    seen = set(lookup)
    per_runbook: dict[str, int] = {}
    best_first = sorted(cited, key=lambda e: -(e.get("score") or 0.0))
    for entry in best_first:
        key = _key(entry)
        runbook = entry.get("parent_document_id")
        if not runbook or key in seen:
            continue
        if per_runbook.get(runbook, 0) >= KB_QA_MAX_PER_RUNBOOK:
            continue
        seen.add(key)
        per_runbook[runbook] = per_runbook.get(runbook, 0) + 1
        added.append(entry)
        if len(added) == KB_QA_MAX_ENTRIES:
            break
    if added:
        rendered[:] = take_over_pushed(rendered, added) + added


#: A source line as replies used to end with (``*Sources: Title A, Title B*``),
#: with or without its emphasis, alone on the last line.
_SOURCE_LINE_RE = re.compile(
    r"(?:\A|\n)[ \t]*[*_]{0,3}Sources:[^\n]*\s*\Z", re.IGNORECASE
)
_WEB_LINK_RE = re.compile(r"\[[^\]\n]*\]\(https?://[^)\s]+\)|https?://[^\s,*)\]]+")


def without_source_line(text: str) -> str:
    """``text`` without a source line the model ended it with. Replies kept in
    the conversation carry one each, so a model copies the habit. Web links in
    the line stay: ``sources`` does not hold them. A reply that is nothing else
    is left as it is."""
    line = _SOURCE_LINE_RE.search(text)
    if line is None:
        return text
    kept = text[: line.start()].rstrip()
    links = _WEB_LINK_RE.findall(line.group())
    if links:
        return "\n\n".join(filter(None, [kept, f"*Sources: {', '.join(links)}*"]))
    return kept or text


def settle_reply_sources(
    response: Any, rendered: Optional[list], citations: Optional[Any]
) -> None:
    """Cite in ``rendered`` the sections ``response`` declares, and take a
    source line out of its text. ``citations`` is the turn's ``KbCitations``,
    ``None`` on a turn without tools."""
    response.agent_response = without_source_line(response.agent_response)
    declared = response.kb_sections_used or []
    seen = citations.in_reply if citations is not None else frozenset()
    used = [section_id for section_id in declared if section_id in seen]
    if citations is not None and (citations.searches or declared):
        logger.info(
            "kb_qa sections: searches=%d shown=%d declared=%d refused=%d",
            citations.searches,
            len(seen),
            len(declared),
            len(declared) - len(used),
        )
    if rendered is None or not used:
        return
    entries = (kb_qa_entry(citations.section(section_id)) for section_id in used)
    add_kb_qa_entries(rendered, [e for e in entries if e is not None])
