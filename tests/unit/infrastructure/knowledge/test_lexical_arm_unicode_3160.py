"""Hybrid retrieval's lexical arm matches across NFC and NFD (#3160).

The contains-gate, the term overlap and the IDF keys compared text that was
only lowercased, so an NFC query missed the same word stored in NFD. Terms and
content now fold through ``fold_text``, and the gate adds to the keyword's own
case variants each case of its NFC form in both forms, ChromaDB's ``$contains``
being a raw substring test. Each test fails on ``main`` except the stated
controls.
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


@pytest.mark.parametrize(
    "query, content",
    [(NFC, NFD), (NFD, NFC), ("J\u030cOB", "ǰob"), ("ǰob", "J\u030cOB")],
)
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


def test_a_keyword_nfc_rewrites_is_ranked_by_the_index_tokenization():
    # Control: as on ``main``. NFC turns U+037E into ``;``, which the index
    # splits on, so the keyword is looked up as its two terms.
    stats = CorpusTermStats(["foo\u037ebar baz", "qux"])

    assert KnowledgeVectorStore._extract_search_keywords(
        "zzzunseen foo\u037ebar", stats=stats
    ) == ["foo\u037ebar", "zzzunseen"]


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


@pytest.mark.parametrize("keyword", ["47k\u2126", "300\u212a", "1\u212b"])
def test_the_gate_admits_a_singleton_as_typed(keyword, collection):
    # Control: ``main`` gates these in; NFC and NFD both rewrite the singleton.
    collection.add(
        ids=["typed"], documents=[f"R1 is {keyword} here"], embeddings=[[0.1, 0.2]]
    )
    clause = KnowledgeVectorStore._where_document_for_keyword(keyword)

    assert collection.get(where_document=clause)["ids"] == ["typed"]
