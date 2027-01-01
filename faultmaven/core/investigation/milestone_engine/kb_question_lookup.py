"""The knowledge-base question lookup: the search behind
``core/investigation/kb_question.py``'s block (design §5.6 of
``orchestration-capabilities.md``)."""

from __future__ import annotations

import logging
from typing import Any

from faultmaven.config.tenant_context import usable_tenant_id
from faultmaven.core.investigation.kb_question import (
    KB_QUESTION_CANDIDATE_FLOOR,
    KB_QUESTION_FETCH_LIMIT,
    KB_QUESTION_MAX_ENTRIES,
    KB_QUESTION_MAX_OTHER_TITLES,
    KB_QUESTION_MAX_PER_RUNBOOK,
    KB_QUESTION_QUERY_MAX_CHARS,
    KB_QUESTION_TRIGGER,
    QUERY_FROM_MESSAGE,
    QUERY_FROM_PROBLEM_STATEMENT,
    QUERY_FROM_QUESTION,
    KbLookup,
    KbLookupStatus,
    excerpt_of,
    section_heading,
)
from faultmaven.core.investigation.milestone_engine.retrieval_scope import (
    case_retrieval_scope,
)
from faultmaven.utils.runbook_id import is_builtin_item_id

logger = logging.getLogger(__name__)


def _admit_diverse(
    ranked: list,
    *,
    limit: int,
    per_runbook: int,
) -> list:
    """Take up to ``limit`` hits, preferring runbook diversity.

    A chunk is one ``### Cause`` of a runbook and a runbook carries 3-10, so a
    plain cut at ``limit`` shows several causes of one runbook while another
    the question also needs is left out (#1379).

    Two passes over one ranked list. The first admits at most
    ``per_runbook`` hits from any single runbook; the second
    BACKFILLS any slots still empty from the hits the cap skipped, in their
    original rank order.

    The backfill is what keeps the cap free. Without it, a query whose answer
    genuinely lives in ONE runbook — the whole pool from a single document, which
    is 5 of 16 queries on the labelled corpus — would render fewer entries than
    the budget allows and the model would see LESS than before the cap existed.
    Diversity is a preference between candidates, not a reason to hand back
    budget: the cap exists because a second relevant runbook was being crowded
    out, and where there is no second runbook there is nothing to protect.

    Rank order is preserved throughout — hits are skipped, never reordered — so
    a runbook that owns the answer still leads.

    Hits whose ``parent_document_id`` is absent are never grouped together. The
    id is what identifies a runbook, and treating "unknown" as a shared key
    would cap unrelated documents against one another — the same falsy-vs-absent
    trap ``_find_live_draft_owning`` states for its own id filter. Each such hit
    counts only against the total.
    """
    seen: dict = {}
    chosen: list = []
    deferred: list = []

    for index, hit in enumerate(ranked):
        if len(chosen) == limit:
            break
        parent = getattr(hit, "parent_document_id", None)
        if parent is not None:
            if seen.get(parent, 0) >= per_runbook:
                deferred.append((index, hit))
                continue
            seen[parent] = seen.get(parent, 0) + 1
        chosen.append((index, hit))

    if len(chosen) < limit:
        chosen.extend(deferred[: limit - len(chosen)])

    # Back into rank order: the backfill appended what the cap skipped, and the
    # lookup's candidates are read best first.
    chosen.sort(key=lambda pair: pair[0])
    return [hit for _, hit in chosen]


def _query_for(case: Any, question: dict) -> tuple[str, str]:
    """What to search with, and where it came from.

    The question's topic — which the classifier already took from the rest of
    the message when the question itself named none ("Our nginx returns 502s.
    Is there a runbook for this?"). Failing that, the case's problem statement:
    the confirmed one, or in INQUIRY, where ``description`` is still empty, the
    one proposed to the user.
    """
    if question["topic"]:
        source = (
            QUERY_FROM_MESSAGE if question.get("from_context") else QUERY_FROM_QUESTION
        )
        return question["topic"], source
    inquiry = getattr(case, "inquiry", None)
    for statement in (
        getattr(case, "description", None),
        getattr(inquiry, "proposed_problem_statement", None),
    ):
        statement = (statement or "").strip()
        if statement:
            return statement[:KB_QUESTION_QUERY_MAX_CHARS], QUERY_FROM_PROBLEM_STATEMENT
    return "", ""


async def look_up_kb_question(deps: Any, case: Any, question: dict) -> KbLookup:
    """Search the knowledge base the case's driver can read, for ``question``.

    ``deps`` carries ``knowledge_service``, ``team_service`` and
    ``share_repository`` (the engine's dependencies). Never raises: a failure
    is the ``UNAVAILABLE`` status, and a case with no usable enterprise, which
    no scoped search can serve (#1775), is ``NOT_SEARCHABLE``.
    """
    if question["kind"] == "listing":
        return KbLookup(status=KbLookupStatus.LISTING)
    query, source = _query_for(case, question)
    if not query:
        return KbLookup(status=KbLookupStatus.NO_TOPIC)
    knowledge_service = getattr(deps, "knowledge_service", None)
    if knowledge_service is None:
        return KbLookup(
            status=KbLookupStatus.UNAVAILABLE, query=query, query_source=source
        )
    if usable_tenant_id(getattr(case, "enterprise_id", None)) is None:
        # Every arm of the scope carries the case's enterprise (#1775): with
        # none, no scoped search exists, and retrying never supplies one. Not
        # a failure, so no traceback; the reply says it cannot check.
        logger.info(
            "Knowledge-base question lookup not run for case %s: the case has "
            "no usable enterprise",
            getattr(case, "case_id", None),
        )
        return KbLookup(
            status=KbLookupStatus.NOT_SEARCHABLE, query=query, query_source=source
        )
    try:
        # A failed team lookup must not narrow the scope silently: a narrowed
        # search would back a "not found" it did not establish.
        scope = await case_retrieval_scope(
            case,
            team_service=getattr(deps, "team_service", None),
            share_repository=getattr(deps, "share_repository", None),
            raise_on_failure=True,
        )
        results = await knowledge_service.search_knowledge(
            query=query,
            limit=KB_QUESTION_FETCH_LIMIT,
            filters=scope,
            min_score=KB_QUESTION_CANDIDATE_FLOOR,
        )
    except Exception:
        logger.warning(
            "Knowledge-base question lookup failed for case %s",
            getattr(case, "case_id", None),
            exc_info=True,
        )
        return KbLookup(
            status=KbLookupStatus.UNAVAILABLE, query=query, query_source=source
        )

    ranked = [
        r for r in results or [] if (r.score or 0.0) >= KB_QUESTION_CANDIDATE_FLOOR
    ]
    if not ranked:
        return KbLookup(status=KbLookupStatus.NOTHING, query=query, query_source=source)

    shown = _admit_diverse(
        ranked, limit=KB_QUESTION_MAX_ENTRIES, per_runbook=KB_QUESTION_MAX_PER_RUNBOOK
    )
    entries = tuple(
        {
            "title": r.title,
            "section": section_heading(r.content or r.snippet),
            "summary": excerpt_of(r.content or r.snippet),
            "score": r.score,
            "type": getattr(r, "document_type", "runbook"),
            "parent_document_id": getattr(r, "parent_document_id", None),
            "trigger": KB_QUESTION_TRIGGER,
            "status": getattr(r, "status", None),
            "last_updated": getattr(r, "last_updated", None),
        }
        for r in shown
    )
    shown_titles = {e["title"] for e in entries}
    others: list[str] = []
    for r in ranked:
        if r.title not in shown_titles and r.title not in others:
            others.append(r.title)
    use = case.runbook_use
    return KbLookup(
        status=KbLookupStatus.CANDIDATES,
        query=query,
        query_source=source,
        entries=entries,
        other_titles=tuple(others[:KB_QUESTION_MAX_OTHER_TITLES]),
        all_left_out=use == "none",
        left_out=frozenset(
            e["parent_document_id"]
            for e in entries
            if e["parent_document_id"]
            and (
                use == "none"
                or (use == "own" and is_builtin_item_id(e["parent_document_id"]))
            )
        ),
    )
