"""The shipped pack in a scratch Chroma, and the labelled queries asked of it.

Used by the recorder beside this file and by
``tests/unit/infrastructure/knowledge/test_kb_ranking_on_shipped_pack.py``. No
model and no network: the pack ships its chunk vectors, and the queries' are in
``query-vectors.npz``.

Chunks carry what ingestion stamps and the ranking reads: the platform
enterprise (without it the store builds no term index, and ranks without IDF),
and the domain, service, status and date of each runbook's frontmatter.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import yaml

from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
from faultmaven.infrastructure.knowledge import knowledge_vector_store as kvs
from faultmaven.models.interfaces import AdmittedRow

HERE = Path(__file__).resolve().parent
PACK = HERE.parents[2] / "resources" / "knowledge" / "pack"
QUERY_VECTORS = HERE / "query-vectors.npz"
GENERATION = "g1"

#: A topic, and the title fragments of the runbooks that cover it; ``None``
#: when the shipped pack covers nothing on it.
TOPICS: list[tuple[str, list[str] | None]] = [
    ("pods OOMKilled with exit code 137", ["OOMKilled", "CrashLoopBackOff"]),
    (
        "postgres running out of connection slots",
        ["PostgreSQL Connection Pool", "RDS Connection"],
    ),
    ("nginx 502 bad gateway", ["NGINX 502"]),
    ("kafka consumer lag", ["Kafka Consumer Lag"]),
    ("redis out of memory", ["Redis Out of Memory"]),
    ("expired TLS certificate", ["TLS Certificate Expiry", "cert-manager"]),
    ("ImagePullBackOff", ["ImagePullBackOff"]),
    ("disk full on a linux server", ["Linux Disk Full"]),
    ("JVM heap OutOfMemoryError", ["JVM OutOfMemoryError"]),
    ("ArgoCD sync failures", ["ArgoCD Application Sync"]),
    ("lambda timeouts", ["Lambda Function Timeout"]),
    ("elasticsearch red cluster health", ["Elasticsearch Cluster"]),
    ("CoreDNS resolution failures", ["CoreDNS"]),
    ("S3 403 access denied", ["S3 403", "IAM Access Denied"]),
    ("stuck terraform state lock", ["Terraform State Lock"]),
    ("mysql replication stopped", ["MySQL"]),
    ("SAP HANA backup failures", None),
    ("Oracle RAC interconnect errors", None),
    ("Cisco ASA VPN tunnel flapping", None),
    ("office printer paper jam", None),
    ("Salesforce Apex governor limits", None),
    ("mainframe CICS abend codes", None),
]

#: Problem statements as a user would type them, labelled the same way.
STATEMENTS: list[tuple[str, list[str]]] = [
    (text, titles)
    for text, titles in json.loads((HERE / "labelled-statements.json").read_text())[
        "positive"
    ]
]


def _frontmatter(runbook: dict[str, Any]) -> dict[str, Any]:
    text = (PACK / "runbooks" / runbook["relpath"]).read_text()
    return yaml.safe_load(text.split("\n---\n", 1)[0].removeprefix("---\n"))


async def load_shipped_pack(
    client: Any,
    rewrite: Callable[[int], dict[str, str]] | None = None,
) -> kvs.KnowledgeVectorStore:
    """A store holding the shipped pack. ``rewrite`` gives, for the n-th
    runbook, metadata that replaces what its frontmatter says."""
    pack = json.loads((PACK / "pack.json").read_text())
    vectors = np.load(PACK / "vectors.npz")["vectors"]
    store = kvs.KnowledgeVectorStore(client)
    docs, embeddings = [], []
    for n, runbook in enumerate(pack["runbooks"]):
        front = _frontmatter(runbook)
        for chunk in runbook["chunks"]:
            docs.append(
                {
                    "id": f"{runbook['item_id']}_chunk_{chunk['chunk_index']}",
                    "content": chunk["text"],
                    "metadata": {
                        "scope": "global",
                        "enterprise_id": STANDALONE_ENTERPRISE_ID,
                        "title": runbook["title"],
                        "parent_document_id": runbook["item_id"],
                        "vector_generation": GENERATION,
                        "chunk_index": chunk["chunk_index"],
                        "total_chunks": len(runbook["chunks"]),
                        **{
                            key: str(front[key])
                            for key in ("domain", "service", "status", "last_updated")
                        },
                        **(rewrite(n) if rewrite else {}),
                    },
                }
            )
            embeddings.append(vectors[chunk["vector_row"]].tolist())
    for start in range(0, len(docs), 500):
        await store.add_documents(
            docs[start : start + 500],
            embeddings=embeddings[start : start + 500],
            collection_name=kvs.KB_COLLECTION,
        )
    return store


async def admit_all(parent_ids: Any) -> dict[str, AdmittedRow]:
    pack = json.loads((PACK / "pack.json").read_text())
    titles = {r["item_id"]: r["title"] for r in pack["runbooks"]}
    return {parent: AdmittedRow(GENERATION, titles[parent]) for parent in parent_ids}
