"""No write of KB document text is longer than ``DRAFT_CONTENT_MAX_CHARS`` (#3155).

Verify publishes what ``frontmatter.dumps`` re-emits after adding ``status``,
``verified_by`` and ``scope``. A key-only flow map of astral characters re-emits
as one escaped block line per key, so a draft well under the bound published
several times it, and ``ingest_runbook`` checked no bound for any caller. Verify
now refuses that text before anything is written, and ``ingest_runbook`` refuses
a longer text as its first statement, the pack seed's included.
"""

from __future__ import annotations

import functools
import json
from unittest.mock import AsyncMock, MagicMock

import frontmatter
import pytest

from faultmaven.bootstrap import kb_init
from faultmaven.exceptions import ValidationException
from faultmaven.modules.knowledge.domain.services import runbook_gate
from faultmaven.modules.knowledge.domain.services.knowledge_service import (
    KnowledgeService,
)
from faultmaven.modules.knowledge.draft_content import DRAFT_CONTENT_MAX_CHARS
from faultmaven.utils.frontmatter import load_post
from faultmaven.utils.runbook_id import item_id_from_runbook_id
from tests.runbook_samples import valid_runbook
from tests.unit.bootstrap.test_kb_init import (
    RUNBOOK_MD,
    _make_session_factory,
    _write_pack,
)
from tests.unit.modules.knowledge.test_drafts_live_in_the_database_1950 import (  # noqa: F401, E501
    TEMPLATE,
    _at_length,
    _ingesting,
    _knowledge,
    _published_items,
    _Replica,
    _row,
    gate_in_process,
    session_factory,
)

pytestmark = [pytest.mark.unit, pytest.mark.knowledge_base]

#: The ruled copy (#3116, B5d's amendments).
RULED = (
    "Verifying rewrites this runbook's frontmatter: it adds the status, the "
    "verifier and the scope, and can re-format what is already there. The "
    "verified runbook would be {verified} characters, over the 100000-character "
    "limit; the draft has {draft}. Shorten the runbook or simplify its "
    "frontmatter, then verify again."
)


def _grown(keys: int = 5000) -> str:
    """A valid runbook whose frontmatter holds a key-only flow map of distinct
    astral characters: 3 characters a key in the draft, 22 re-emitted."""
    flow = ", ".join(chr(0x1F300 + i) for i in range(keys))
    return valid_runbook("Pool Exhausted Grown By Verify").replace(
        "status: draft\n", f"status: draft\nnotes: {{{flow}}}\n", 1
    )


def _verified_length(text: str) -> int:
    """The length of the text verify would publish (no account reader: the
    verifier's name is empty; TEMPLATE's scope)."""
    post = load_post(text)
    post.metadata.update(status="verified", verified_by="", scope="personal")
    return len(frontmatter.dumps(post))


async def test_a_verify_that_grows_past_the_bound_is_refused_and_writes_nothing(
    session_factory, tmp_path, monkeypatch, gate_in_process
):
    monkeypatch.chdir(tmp_path)
    knowledge = _ingesting(session_factory)
    pod = _Replica(tmp_path, session_factory, knowledge)
    created = await pod.service.create_runbook_from_template(**TEMPLATE)
    cid, did = created["conversion_id"], created["draft"].draft_id
    grown = _grown()
    edited = await pod.service.update_draft(cid, did, "u1", grown)
    assert edited.validation.passed, edited.validation.errors
    verified = _verified_length(grown)
    assert len(grown) < DRAFT_CONTENT_MAX_CHARS < verified
    copy = RULED.format(verified=verified, draft=len(grown))
    gated: list[int] = []

    async def spy(checks, principal, slot_wait=None):
        gated.extend(len(text) for _name, text in checks)
        return await gate_in_process(checks, principal, slot_wait)

    monkeypatch.setattr(runbook_gate, "_run", spy)

    with pytest.raises(ValidationException) as refused:
        await pod.service.verify_draft(cid, did, "u1")
    batch = await pod.service.verify_batch([(cid, did)], "u1")

    assert str(refused.value) == copy
    assert (batch["failed"], batch["results"][0]["error"]) == (1, copy)
    knowledge.ingest_runbook.assert_not_awaited()
    # The grown text never reaches the gate's worker: refused before the call.
    assert max(gated, default=0) <= DRAFT_CONTENT_MAX_CHARS
    row = await _row(session_factory, did)
    assert (row.content, row.status, row.knowledge_item_id) == (grown, "draft", None)
    # Still editable, and verify publishes the edited text within the bound.
    shorter = valid_runbook("Pool Exhausted Shortened")
    assert (await pod.service.update_draft(cid, did, "u1", shorter)).validation.passed
    assert (await pod.service.verify_draft(cid, did, "u1")).status == "verified"


async def test_ingest_runbook_refuses_text_over_the_bound_and_accepts_it_at_the_bound(
    session_factory,
):
    knowledge = _knowledge(session_factory)

    async def record(_session) -> bool:
        return True

    async def ingest(document_id: str, content: str) -> int:
        return await knowledge.ingest_runbook(
            document_id=document_id,
            title="Pool Exhausted",
            content=content,
            enterprise_id=TEMPLATE["enterprise_id"],
            scope="personal",
            owner_id="u1",
            record=record,
        )

    over = _at_length("Pool Exhausted Over The Bound", DRAFT_CONTENT_MAX_CHARS + 1)
    with pytest.raises(ValidationException) as refused:
        await ingest("kb_0123456789abcdef", over)

    assert str(refused.value) == (
        "A runbook draft holds at most 100000 characters; this one has 100001."
    )
    assert await _published_items(session_factory) == []
    knowledge._index_document_in_vector_store.assert_not_awaited()

    at_bound = _at_length("Pool Exhausted At The Bound", DRAFT_CONTENT_MAX_CHARS)
    assert await ingest("kb_fedcba9876543210", at_bound) == 3
    assert await _published_items(session_factory) == ["kb_fedcba9876543210"]


async def test_a_pack_runbook_over_the_bound_fails_and_the_others_seed(tmp_path):
    """Through ``bootstrap_kb``'s loop: the real ``ingest_runbook`` refuses it,
    the per-runbook ``except`` records it in ``result.failed``, and the next
    runbook seeds."""
    big = RUNBOOK_MD.replace("example-runbook", "big-runbook")
    big += "x" * (DRAFT_CONTENT_MAX_CHARS + 1 - len(big))
    pack_dir = _write_pack(tmp_path, chunk_texts=("a", "b", "c", "d"))
    manifest = json.loads((pack_dir / "pack.json").read_text())
    small = manifest["runbooks"][0]
    small["chunks"] = small["chunks"][:2]
    (pack_dir / "runbooks/global/big.md").write_text(big, encoding="utf-8")
    manifest["runbooks"].insert(
        0,
        {
            **small,
            "item_id": item_id_from_runbook_id("big-runbook"),
            "relpath": "global/big.md",
            "content_hash": "f" * 64,
            "chunks": [
                {"chunk_index": i, "vector_row": i + 2, "text": t}
                for i, t in enumerate(("c", "d"))
            ],
        },
    )
    (pack_dir / "pack.json").write_text(json.dumps(manifest), encoding="utf-8")
    real = KnowledgeService.__new__(KnowledgeService)
    real._index_document_in_vector_store = AsyncMock(return_value=2)
    real._insert_pack_row = AsyncMock(return_value=True)
    service = MagicMock()
    service.ingest_runbook = functools.partial(KnowledgeService.ingest_runbook, real)

    result = await kb_init.bootstrap_kb(
        knowledge_service=service,
        db_session_factory=_make_session_factory(existing_row=None),
        enterprise_id="ent-test",
        project_root=tmp_path,
        pack_dir=pack_dir,
    )

    assert [path for path, _reason in result.failed] == ["global/big.md"]
    assert result.failed[0][1].startswith("ValidationException")
    assert result.ingested == ["global/example.md"]
    (inserted,) = real._insert_pack_row.await_args_list
    assert inserted.args[0].item_id == item_id_from_runbook_id("example-runbook")
    real._index_document_in_vector_store.assert_awaited_once()
