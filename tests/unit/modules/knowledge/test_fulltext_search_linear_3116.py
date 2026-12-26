"""``POST /documents/search``, linear under a declared query limit (#3116 B5b).

The full-text search scores up to 500 documents in the API process. On ``main``
its phrase test compared the query's token list at every offset of a document's
(query tokens x content), and its excerpt ran one regex over the content for
each query token until one was found. Now the phrase test is one substring
search over the space-joined tokens, the excerpt finds the phrase by at most
two such searches and reads the content's words a fixed number of times, the
service refuses a query over ``KB_QUERY_MAX_CHARS`` before anything runs, and
the scoring runs on a thread.

The answers within the limit are ``main``'s: ``_main_contains_phrase`` and
``_main_match_excerpt`` below are ``main``'s functions at ``78b0e8669``, copied
unchanged, and are run as the oracle. The excerpt's is ``main``'s wherever
``main`` anchored where the words rule does (``_main_anchors_by_words``, #3161).
"""

from __future__ import annotations

import re
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from faultmaven.models.exceptions import KnowledgeQueryTooLong
from faultmaven.models.interfaces import KB_QUERY_MAX_CHARS
from faultmaven.modules.knowledge.domain.models.knowledge_item import (
    KnowledgeItemType,
)
from faultmaven.modules.knowledge.domain.services import knowledge_service as ks
from faultmaven.modules.knowledge.infrastructure.persistence.knowledge_item_repository import (  # noqa: E501
    DatabaseKnowledgeItemRepository,
)
from tests.wallclock import assert_linear_growth

pytestmark = pytest.mark.unit

_PACK = Path(__file__).parents[4] / "resources/knowledge/pack/runbooks"


# --- main's functions at 78b0e8669, the oracle --------------------------------


def _main_contains_phrase(field_tokens, query_tokens):
    span = len(query_tokens)
    if not span or span > len(field_tokens):
        return False
    return any(
        field_tokens[i : i + span] == query_tokens
        for i in range(len(field_tokens) - span + 1)
    )


def _main_token_position(lowered, token):
    match = re.search(rf"\b{re.escape(token)}\b", lowered)
    return match.start() if match else -1


def _main_match_excerpt(query_tokens, content):
    if not content or not query_tokens:
        return ""

    lowered = content.lower()
    position = -1
    matched_len = 0

    phrase = " ".join(query_tokens)
    if len(query_tokens) > 1:
        position = lowered.find(phrase)
        matched_len = len(phrase)

    if position < 0:
        for token in query_tokens:
            found = _main_token_position(lowered, token)
            if found >= 0:
                position, matched_len = found, len(token)
                break

    if position < 0:
        excerpt = content[: ks._EXCERPT_RADIUS * 2].strip()
        return f"{excerpt}..." if len(content) > ks._EXCERPT_RADIUS * 2 else excerpt

    start = max(0, position - ks._EXCERPT_RADIUS)
    end = min(len(content), position + matched_len + ks._EXCERPT_RADIUS)
    excerpt = content[start:end].strip()
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(content) else ""
    return f"{prefix}{excerpt}{suffix}"


def _main_anchors_by_words(query_tokens, content):
    """Whether ``main``'s character search finds the phrase where the words rule
    does (its first place as whole words, else its first with the last word
    continuing), or both find none."""
    lowered = content.lower()
    phrase = r"\b" + r"\W+".join(map(re.escape, query_tokens))
    words = re.search(rf"{phrase}\b", lowered) or re.search(phrase, lowered)
    at = words.start() if words else -1
    return len(query_tokens) < 2 or lowered.find(" ".join(query_tokens)) == at


_match_excerpt = ks._match_excerpt


def _oracle_match_excerpt(query_tokens, content):
    """``main``'s excerpt, or the excerpt itself where the rule changed it."""
    if content and not _main_anchors_by_words(query_tokens, content):
        return _match_excerpt(query_tokens, content)
    return _main_match_excerpt(query_tokens, content)


# --- Growth: content and query tokens grow together, up to both limits ---------

#: Characters of content per query token, so the top size, 100,000 characters
#: (``DRAFT_CONTENT_MAX_CHARS``, a written runbook's bound), meets queries of at
#: most ``KB_QUERY_MAX_CHARS``.
_CHARS_PER_TOKEN = 200


def _phrase_payload(n: int):
    """``n`` characters of ``a`` words, and a query of ``a`` words ending in
    ``b``: ``main`` compared all of it at every offset."""
    query = ["a"] * (n // _CHARS_PER_TOKEN - 1) + ["b"]
    return query, "a " * (n // 2)


#: Two-letter words, none in the content, then one that is (``main`` ran one
#: regex over the content for each absent word first).
_ABSENT = ["".join(p) for p in product("abcdefghijklmnopqrstuvwxyz", repeat=2)]


def _excerpt_payload(n: int):
    words = n // 300
    return _ABSENT[:words] + ["9"], "9 " * (n // 2)


def _dotted_excerpt_payload(n: int):
    """The match after ``n`` characters of ``İ``, each lowering to two, so its
    offset is mapped back into the content (#3154)."""
    query, _ = _excerpt_payload(n)
    return query, "İ" * (n - 2) + " 9"


def _late_phrase_payload(n: int):
    """The phrase stands only as the last of the content's many words."""
    query, content = _phrase_payload(n - 2)
    return query, content + "b"


_EXCERPT_PAYLOADS = [
    _excerpt_payload,
    _dotted_excerpt_payload,
    _late_phrase_payload,
    _phrase_payload,
]


def test_payloads_are_within_the_query_limit():
    for payload in _EXCERPT_PAYLOADS:
        query, content = payload(100_000)
        assert len(" ".join(query)) <= KB_QUERY_MAX_CHARS
        assert len(content) <= 100_000


@pytest.mark.performance
def test_the_phrase_score_is_linear_in_content_and_query_together():
    assert_linear_growth(
        lambda p: ks._score_text_match(p[0], "", p[1]),
        _phrase_payload,
        small=100_000 // 64,
        step=8,
        max_escalations=0,
        undecided_repeats=2,
        label="_score_text_match",
    )


@pytest.mark.performance
@pytest.mark.parametrize("payload", _EXCERPT_PAYLOADS)
def test_the_excerpt_is_linear_in_content_and_query_together(payload):
    assert_linear_growth(
        lambda p: ks._match_excerpt(p[0], p[1]),
        payload,
        small=100_000 // 64,
        step=8,
        max_escalations=0,
        undecided_repeats=2,
        label="_match_excerpt",
    )


# --- The answers are main's ---------------------------------------------------

_TOKEN_LISTS = [
    [],
    ["a"],
    ["b"],
    ["a", "a"],
    ["a", "b"],
    ["b", "a"],
    ["a", "a", "b"],
    ["a", "b", "a", "b"],
    ["ab"],
    ["a", "ab"],
    ["ab", "a", "b", "a", "a"],
    ["x_y", "1", "ß", "i̇"],
]


def test_the_phrase_test_is_mains_over_every_pair():
    for field, query in product(_TOKEN_LISTS, repeat=2):
        assert ks._contains_phrase(field, query) == _main_contains_phrase(
            field, query
        ), (field, query)


def _pack_bodies() -> list[str]:
    bodies = [p.read_text(encoding="utf-8") for p in sorted(_PACK.rglob("*.md"))]
    assert len(bodies) > 50, _PACK
    return bodies


_QUERIES = [
    "PostgreSQL connection timeout",
    "connection timeout",
    "kubectl get pods",
    "ENOSPC",
    "zzznomatch kafka",
    "zzznomatch qqq",
    "out of memory killed",
    "the",
    "a",
    "certificate expired x509",
    "İstanbul ß",
    "redis",
    "replication lag replica",
]


def test_the_excerpt_is_mains_over_the_pack():
    phrases = 0
    for body in _pack_bodies():
        for query in _QUERIES:
            tokens = ks._tokenize(query)
            if not _main_anchors_by_words(tokens, body):
                continue
            phrases += len(tokens) > 1 and " ".join(tokens) in body.lower()
            assert ks._match_excerpt(tokens, body) == _main_match_excerpt(
                tokens, body
            ), query
    assert phrases > 10


def _pack_items():
    return [
        SimpleNamespace(
            item_id=f"kb_{i:012d}",
            title=path.stem.replace("-", " "),
            content=path.read_text(encoding="utf-8"),
            tags=["k8s"] if i % 3 else [],
            category="storage" if i % 2 else "network",
            metadata={"priority": ("high", "medium", "low")[i % 3]},
            item_type=KnowledgeItemType.RUNBOOK,
        )
        for i, path in enumerate(sorted(_PACK.rglob("*.md")))
    ]


def _service():
    service = ks.KnowledgeService.__new__(ks.KnowledgeService)
    service._db_session_factory = MagicMock()
    return service


async def _search(service, query, **kwargs):
    with patch.object(
        DatabaseKnowledgeItemRepository,
        "list_for_inventory",
        AsyncMock(return_value=_pack_items()),
    ):
        return await service.fulltext_search_documents(
            query, user=SimpleNamespace(user_id="u1"), **kwargs
        )


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"limit": 100, "rank_by": "priority"},
        {"tags": ["k8s"], "category": "storage"},
    ],
)
async def test_the_search_answers_as_main_over_the_pack(kwargs):
    service = _service()
    for query in _QUERIES:
        answer = await _search(service, query, **kwargs)
        with (
            patch.object(ks, "_contains_phrase", _main_contains_phrase),
            patch.object(ks, "_match_excerpt", _oracle_match_excerpt),
        ):
            mains = await _search(service, query, **kwargs)
        assert "error" not in answer
        assert answer == mains, query


# --- The limit ------------------------------------------------------------------


async def test_a_longer_query_is_refused_before_anything_runs():
    service = _service()
    length = KB_QUERY_MAX_CHARS + 1

    with pytest.raises(KnowledgeQueryTooLong) as refused:
        await service.fulltext_search_documents("a" * length)

    assert (refused.value.length, refused.value.limit) == (length, KB_QUERY_MAX_CHARS)
    service._db_session_factory.assert_not_called()


async def test_a_query_at_the_limit_runs():
    answer = await _search(_service(), "redis " * (KB_QUERY_MAX_CHARS // 6))
    assert "error" not in answer and answer["total_results"] > 0


def test_the_route_answers_a_longer_query_422():
    from faultmaven.api.v1.auth_dependencies import get_current_user_optional
    from faultmaven.modules.knowledge.api.routes import get_knowledge_service, router

    service = MagicMock(fulltext_search_documents=AsyncMock())
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_knowledge_service] = lambda: service
    app.dependency_overrides[get_current_user_optional] = lambda: None

    response = TestClient(app).post(
        "/knowledge/documents/search", json={"query": "a" * (KB_QUERY_MAX_CHARS + 1)}
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "Query cannot exceed 1000 characters"
    service.fulltext_search_documents.assert_not_awaited()
