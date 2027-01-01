"""The runbook sections a reply drew on, cited in the turn's ``sources``.

A search also returns sections about other problems, so what was found is not
what the reply used (#3650). The reply declares the ids it drew on
(``kb_sections_used``); each that was in front of it, in a ``kb_qa`` result
(``KbCitations.in_reply``) or in the prompt itself (``kb_prompt.py``), becomes
an entry of the shape the question lookup reports
(``TURN_METADATA_KB_PROMPTED``), its ``trigger`` saying which. ``sources`` is
the only citation of a runbook: it is checked for each reader, which a title
written into the stored reply is not, so runbooks are taken out of a source
line the model writes.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Iterable, Optional

from faultmaven.core.investigation.kb_prompt import PROMPT_SECTION_ID
from faultmaven.core.investigation.kb_question import (
    KB_QA_TRIGGER,
    KB_QUESTION_TRIGGER,
    KB_STATEMENT_TRIGGER,
    excerpt_of,
    section_heading,
    section_key,
)
from faultmaven.core.investigation.milestone_engine.response_synthesis import (
    is_agent_response_synthesized,
)
from faultmaven.modules.case.contracts import TurnRunbooks

logger = logging.getLogger(__name__)


def kb_entry(chunk: Any, trigger: str = KB_QA_TRIGGER) -> Optional[dict[str, Any]]:
    """One used section as a reported entry (the lookup's shape), or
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
        "trigger": trigger,
        "status": metadata.get("status"),
        "last_updated": metadata.get("last_updated"),
    }


def _key(entry: dict[str, Any]) -> tuple[str, str]:
    return section_key(entry.get("parent_document_id"), entry.get("summary"))


def add_used_entries(rendered: list, cited: Iterable[dict[str, Any]]) -> None:
    """Add ``cited`` to the turn's report ``rendered``, each section once, the
    best-scored first.

    A section the question lookup also carries stays the lookup's: it answers
    what the user asked. Entries without a document id are not citable and
    are left out. Changes ``rendered`` in place: it is the list the engine
    reports.
    """
    added: list[dict[str, Any]] = []
    seen = {
        _key(e)
        for e in rendered
        if isinstance(e, dict) and e.get("trigger") == KB_QUESTION_TRIGGER
    }
    for entry in sorted(cited, key=lambda e: -(e.get("score") or 0.0)):
        key = _key(entry)
        if not entry.get("parent_document_id") or key in seen:
            continue
        seen.add(key)
        added.append(entry)
    rendered.extend(added)


#: The start of a source line, and a heading over a list of sources.
_SOURCES_RE = re.compile(
    r"[\s>#-]*(?P<open>[*_]*)sources?(?P<closed>[*_]*\s*:[*_]*)", re.IGNORECASE
)
_HEADING_RE = re.compile(r"[\s>*_#-]*sources?[*_:\s]*", re.IGNORECASE)
_BULLET_RE = re.compile(r"\s*(?:[-*+•]|\d+[.)])\s")
#: What may stand beside a title in an entry that names only runbooks: the
#: words of the label ``kb_qa`` shows it under.
_BESIDE_TITLE_RE = re.compile(
    r"\b(?:and|runbooks?|scope|personal|team|global|match|status|verified|draft"
    r"|kb\d+|[01]\.\d+)\b",
    re.IGNORECASE,
)
_BRACKET_OR_COMMA_RE = re.compile(r"[()\[\]]|[,;]\s+")


def _entries(line: str) -> list[str]:
    """``line`` split at its commas, but not at one inside brackets."""
    entries, start, depth = [], 0, 0
    for mark in _BRACKET_OR_COMMA_RE.finditer(line):
        if mark.group() in ("(", "["):
            depth += 1
        elif mark.group() in (")", "]"):
            depth = max(0, depth - 1)
        elif not depth:
            entries.append(line[start : mark.start()])
            start = mark.end()
    return [*entries, line[start:]]


def _other_sources(entries: str, runbooks: re.Pattern[str]) -> Optional[list[str]]:
    """The comma-separated ``entries`` that are not only a runbook's title, or
    ``None`` when every one of them is kept."""
    titles: list[str] = []

    def hold(title: re.Match[str]) -> str:
        titles.append(title.group())
        return "\0"  # a title can hold a comma

    parts = _entries(runbooks.sub(hold, entries.replace("\0", "")))
    kept = []
    for part in parts:
        beside = _BESIDE_TITLE_RE.sub("", part.replace("\0", " "))
        names_only_runbooks = "\0" in part and not re.search(r"[^\W_]", beside)
        whole = re.sub("\0", lambda _: titles.pop(0), part)
        if not names_only_runbooks:
            kept.append(whole)
    return None if len(kept) == len(parts) else kept


def without_runbook_sources(text: str, titles: Iterable[str]) -> str:
    """``text`` with the runbooks ``titles`` names taken out of the source line,
    or list of sources, it ends with. Replies kept in the conversation carry
    such lines, so a model copies the habit.

    Everything else in the line stays: a file of the case, a web page, a
    sentence. ``sources`` holds none of them. A reply that is nothing but the
    line is left as it is."""
    names = sorted({t for t in titles if t and t.strip()}, key=len, reverse=True)
    if not names:
        return text
    runbooks = re.compile("|".join(map(re.escape, names)), re.IGNORECASE)
    lines = text.rstrip().split("\n")
    line = _SOURCES_RE.match(lines[-1])
    if line is not None:
        entries, emphasis = lines[-1][line.end() :], line["open"]
        if emphasis and line["closed"].strip() == ":":
            entries = entries.removesuffix(emphasis)
        others = _other_sources(entries, runbooks)
        if others is None:
            return text
        body = lines[:-1]
        if others:
            body.append("Sources: " + ", ".join(others).strip())
    else:
        first = len(lines)
        while first and (_BULLET_RE.match(lines[first - 1]) or not lines[first - 1]):
            first -= 1
        if not first or not _HEADING_RE.fullmatch(lines[first - 1]):
            return text
        others = [
            entry
            for entry in lines[first:]
            if entry and _other_sources(_BULLET_RE.sub("", entry, 1), runbooks) != []
        ]
        body = lines[:first] + others if others else lines[: first - 1]
    return "\n".join(body).rstrip() or text


def _runbook_titles(rendered: Optional[list], citations: Optional[Any]) -> set[str]:
    """The runbooks this turn put in front of the model, as it can name them."""
    titles = {str(e.get("title") or "") for e in rendered or [] if isinstance(e, dict)}
    for chunk in citations.found() if citations is not None else ():
        entry = kb_entry(chunk)
        if entry is None or not entry["title"]:
            continue
        titles.add(str(entry["title"]))
        heading = section_heading(chunk.get("content"))
        if heading:
            titles.add(f"{entry['title']} / {heading}")
    return titles


def settle_reply_sources(
    response: Any,
    rendered: Optional[list],
    citations: Optional[Any],
    runbooks: Optional[TurnRunbooks] = None,
) -> None:
    """Cite in ``rendered`` the sections ``response`` declares, and take the
    runbooks out of a source line in its text. ``citations`` is the turn's
    ``KbCitations``, ``None`` on a turn that searched nothing.

    ``rendered`` arrives with the sections the prompt carried still marked
    (``PROMPT_SECTION_ID``). Whatever the reply is, they leave it here, and come
    back as entries only when declared. ``runbooks`` is the turn's record, and
    takes the counts."""
    in_prompt = {}
    if rendered is not None:
        in_prompt = {
            e[PROMPT_SECTION_ID]: e["chunk"] for e in rendered if PROMPT_SECTION_ID in e
        }
        rendered[:] = [e for e in rendered if PROMPT_SECTION_ID not in e]
    in_results = citations.in_reply if citations is not None else frozenset()
    if runbooks is not None:
        runbooks.shown = len(in_prompt.keys() | in_results)
    if is_agent_response_synthesized(response):
        return  # the engine's own text, which draws on nothing
    response.agent_response = without_runbook_sources(
        response.agent_response, _runbook_titles(rendered, citations)
    )
    declared = response.kb_sections_used or []
    used = [i for i in declared if i in in_prompt or i in in_results]
    if runbooks is not None:
        runbooks.declared = len(declared)
        runbooks.refused = len(declared) - len(used)
    if rendered is None or not used:
        return
    entries = (
        (
            kb_entry(in_prompt[i], KB_STATEMENT_TRIGGER)
            if i in in_prompt
            else kb_entry(citations.section(i))
        )
        for i in used
    )
    add_used_entries(rendered, [e for e in entries if e is not None])
