"""Record the knowledge-base question lookup's search for a labelled topic set.

Offline: a scratch Chroma built from the shipped pack's pre-built vectors, the
real hybrid pipeline (``KnowledgeVectorStore.hybrid_search``), and the local
BGE-M3 model for the query embedding. No server, no provider key, no LLM.

Each topic is searched the way ``kb_question_lookup.look_up_kb_question``
searches it — the bare topic, ``KB_QUESTION_FETCH_LIMIT`` results, admitted at
``KB_QUESTION_CANDIDATE_FLOOR`` — and every result is written to
``question-lookups.json`` beside this file. The vectors of these topics and of the
labelled statements go to ``query-vectors.npz``, which
``tests/unit/infrastructure/knowledge/test_kb_ranking_on_shipped_pack.py`` searches
with. The unit test
``tests/unit/core/investigation/test_kb_question_floor_recording.py`` replays
the recording through the lookup itself.

Run from the repository root (BGE-M3 must be in the local model cache):

    HF_HUB_OFFLINE=1 python -m tests.eval.kb_retrieval.record_question_lookups <scratch_dir>
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from pathlib import Path

import chromadb
import numpy as np

from faultmaven.core.investigation.kb_question import (
    KB_QUESTION_CANDIDATE_FLOOR,
    KB_QUESTION_FETCH_LIMIT,
)
from faultmaven.infrastructure import query_embedder
from faultmaven.infrastructure.knowledge import knowledge_vector_store as kvs
from tests.eval.kb_retrieval.shipped_pack import (
    PACK,
    QUERY_VECTORS,
    STATEMENTS,
    TOPICS,
    admit_all,
    load_shipped_pack,
)

HERE = Path(__file__).resolve().parent


async def _record(scratch: Path) -> dict:
    pack = json.loads((PACK / "pack.json").read_text())
    path = scratch / "chroma"
    shutil.rmtree(path, ignore_errors=True)
    store = await load_shipped_pack(chromadb.PersistentClient(path=str(path)))
    # BGE-M3 loads in ~15 s in the query worker and the embedder guard times
    # out at 10 s.
    await query_embedder.start()

    queries = [text for text, _ in TOPICS] + [text for text, _ in STATEMENTS]
    np.savez_compressed(
        QUERY_VECTORS,
        queries=np.array(queries),
        vectors=np.array(
            [await store._embed_query_or_raise(q, "record") for q in queries],
            dtype=np.float32,
        ),
    )

    rows = []
    for topic, covered_by in TOPICS:
        hits = await store.hybrid_search(
            kvs.KB_COLLECTION,
            topic,
            k=KB_QUESTION_FETCH_LIMIT,
            where={"scope": "global"},
            min_score=KB_QUESTION_CANDIDATE_FLOOR,
            admit=admit_all,
        )
        rows.append(
            {
                "topic": topic,
                "covered_by": covered_by,
                "results": [
                    {
                        "title": (h.get("metadata") or {}).get("title"),
                        "parent_document_id": (h.get("metadata") or {}).get(
                            "parent_document_id"
                        ),
                        "score": round(float(h.get("score") or 0.0), 4),
                        "rerank_score": round(float(h.get("rerank_score") or 0.0), 4),
                        "head": (h.get("content") or "")[:160],
                    }
                    for h in hits
                ],
            }
        )
    return {
        "pack_version": pack["version"],
        "pack_vectors_sha256": pack["vectors_sha256"],
        "fetch_limit": KB_QUESTION_FETCH_LIMIT,
        "admission_floor": KB_QUESTION_CANDIDATE_FLOOR,
        "rows": rows,
    }


def main() -> None:
    recording = asyncio.run(_record(Path(sys.argv[1])))
    out = HERE / "question-lookups.json"
    out.write_text(json.dumps(recording, indent=1, ensure_ascii=False) + "\n")
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
