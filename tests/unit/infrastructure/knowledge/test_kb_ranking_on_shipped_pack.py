"""What a runbook is about decides its rank, on the pack we ship.

Status and age used to be full signals of the reranker, so the first verified
runbooks outranked unverified ones that answered the question: with ten of the
91 verified, 12 of these 16 topics and 11 of the 16 statements found their
runbook first, down from 14 and 14, and one topic lost it from the results.
They are now a bounded tie-break (``RERANK_MARGIN_TRUST``,
``RERANK_MARGIN_FRESHNESS``). Term overlap used to read a chunk without its
runbook's title, so "disk full on a linux server" found Linux Disk Full ninth.

The real hybrid search over the shipped chunks and vectors, in a scratch
Chroma; the queries' vectors are recorded (``query-vectors.npz``), so no model
runs. A runbook edit that lowers a count below its floor has made a labelled
query find its runbook worse: read the failure's list before moving the floor.
"""

from __future__ import annotations

import chromadb
import numpy as np
import pytest

from faultmaven.infrastructure.knowledge import knowledge_vector_store as kvs
from tests.chroma_clients import closed_at_teardown
from tests.eval.kb_retrieval.shipped_pack import (
    QUERY_VECTORS,
    STATEMENTS,
    TOPICS,
    admit_all,
    load_shipped_pack,
)

pytestmark = pytest.mark.unit

COVERED_TOPICS = [(topic, titles) for topic, titles in TOPICS if titles]

#: How many of the 16 of each set find a right runbook first.
TOPICS_FLOOR = 15
STATEMENTS_FLOOR = 15


def _as_shipped(n: int) -> dict[str, str]:
    return {}


def _a_few_verified(n: int) -> dict[str, str]:
    """One runbook in nine verified and new, the rest old drafts."""
    if n % 9 == 0:
        return {"status": "verified", "last_updated": "2027-01-01"}
    return {"status": "draft", "last_updated": "2026-06-24"}


def _mixed(n: int) -> dict[str, str]:
    return {
        "status": ("draft", "in-review", "verified", "stale")[n % 4],
        "last_updated": ("2024-03-01", "2025-11-01", "2026-12-20")[n % 3],
    }


@pytest.mark.parametrize("rewrite", [_as_shipped, _a_few_verified, _mixed])
async def test_the_right_runbook_comes_first_whatever_the_statuses(
    rewrite, tmp_path, monkeypatch
):
    recorded = np.load(QUERY_VECTORS)
    vectors = dict(zip(recorded["queries"].tolist(), recorded["vectors"].tolist()))

    async def embed(self, query, operation):
        return vectors[query]

    monkeypatch.setattr(kvs.KnowledgeVectorStore, "_embed_query_or_raise", embed)
    store = await load_shipped_pack(
        closed_at_teardown(chromadb.PersistentClient(path=str(tmp_path))), rewrite
    )

    async def missed(labelled):
        out = []
        for query, titles in labelled:
            hits = await store.hybrid_search(
                kvs.KB_COLLECTION,
                query,
                k=10,
                where={"scope": "global"},
                min_score=0.45,
                admit=admit_all,
            )
            found = [hit["metadata"]["title"] for hit in hits]
            assert any(
                t in title for title in found for t in titles
            ), f"{query!r}: its runbook is not among {found}"
            if not any(t in found[0] for t in titles):
                out.append((query, found[0]))
        return out

    topics = await missed(COVERED_TOPICS)
    statements = await missed(STATEMENTS)
    assert len(COVERED_TOPICS) - len(topics) >= TOPICS_FLOOR, topics
    assert len(STATEMENTS) - len(statements) >= STATEMENTS_FLOOR, statements
