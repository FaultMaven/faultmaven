"""Hybrid retrieval's lexical arm matches across NFC and NFD (#3160).

The contains-gate, the term overlap and the IDF keys compared text that was
only lowercased, so an NFC query missed the same word stored in NFD. Terms and
content now fold through ``fold_text``, and the gate carries each case variant
in both forms, ChromaDB's ``$contains`` being a raw substring test. Each test
fails on ``main`` except the stated control.
"""

from __future__ import annotations

import unicodedata

import pytest

from faultmaven.infrastructure.knowledge.knowledge_vector_store import (
    CorpusTermStats,
    KnowledgeVectorStore,
    _tokenize,
)

pytestmark = pytest.mark.unit

NFC = unicodedata.normalize("NFC", "Résumé")
NFD = unicodedata.normalize("NFD", "Résumé")


def test_both_forms_tokenize_alike():
    assert _tokenize(f"the {NFD} upload") == _tokenize(f"the {NFC} upload")


@pytest.mark.parametrize("query, content", [(NFC, NFD), (NFD, NFC)])
def test_term_overlap_counts_the_other_form(query, content):
    terms = KnowledgeVectorStore._extract_query_terms(f"{query} upload")
    stats = CorpusTermStats([f"{content} upload", "disk upload"])

    assert KnowledgeVectorStore._compute_term_overlap(terms, content) == 0.5
    assert KnowledgeVectorStore._compute_term_overlap(
        terms, content, stats=stats
    ) == pytest.approx(stats.idf(terms[0]) / sum(stats.idf(t) for t in terms))


def test_the_idf_key_of_an_nfc_term_counts_nfd_chunks():
    stats = CorpusTermStats(["disk failed", "disk failed", f"{NFD} upload failed"])
    (term,) = KnowledgeVectorStore._extract_query_terms(NFC)

    assert stats.document_frequency(term) == 1
    # Seen, and rarer than ``disk``: it gets the first probe.
    assert KnowledgeVectorStore._extract_search_keywords(
        f"disk {NFC}", stats=stats
    ) == [NFC, "disk"]


def test_an_ascii_keyword_gates_as_on_main():
    # Control: ``main``'s case variants, nothing added.
    clause = KnowledgeVectorStore._where_document_for_keyword("ENOSPC")

    assert clause == {"$or": [{"$contains": v} for v in ("ENOSPC", "enospc", "Enospc")]}


@pytest.fixture
def collection():
    import chromadb
    from chromadb.config import Settings

    client = chromadb.EphemeralClient(
        settings=Settings(
            anonymized_telemetry=False,
            allow_reset=False,
            environment="",
            is_persistent=False,
        )
    )
    coll = client.create_collection("unicode_fold_3160")
    yield coll
    client.delete_collection("unicode_fold_3160")


@pytest.mark.parametrize("keyword", [NFC, NFD, NFC.lower(), NFD.upper()])
def test_the_gate_admits_both_stored_forms(keyword, collection):
    collection.add(
        ids=["nfd", "nfc", "none"],
        documents=[f"my {NFD} here", f"my {NFC} here", "nothing"],
        embeddings=[[0.1, 0.2], [0.2, 0.1], [0.3, 0.3]],
    )
    clause = KnowledgeVectorStore._where_document_for_keyword(keyword)

    assert sorted(collection.get(where_document=clause)["ids"]) == ["nfc", "nfd"]
