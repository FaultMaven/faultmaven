"""#3252: the evidence block is fitted to the bounds the allocator grants, so
the allocator never cuts it, across head density, history density, file
count, conversation length and budget.

Every element the block renders is closed, and every file uploaded this turn
is rendered or counted (and, among the first 20, named) in the omitted marker
as this turn's.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime

import pytest

from faultmaven.core.investigation.prompts.context_builder.assembly import (
    build_investigation_context,
)
from faultmaven.modules.case.contracts import UploadedFile
from tests.unit.core.investigation.test_context_sliding_window import (
    _make_case_with_evidence,
    _make_evidence,
)

pytestmark = pytest.mark.unit

HEADS = {
    "prose": "The pods restarted twice before settling. " * 80,
    "cjk": "".join(chr(0x4E00 + i * 7919 % 20000) for i in range(3000)),
    "kv": "kv=1 " * 800,
    "mixed": ("ab12 " * 300) + "缓存命中率下降 " * 120,
}
HISTORIES = {
    "plain": "H" * 600,
    "dense": "".join(chr(0x4E00 + i * 7919 % 20000) for i in range(3800)),
}
_OPEN = re.compile(r"<(uploaded_file|evidence) [^>]*?(?<!/)>")
_CLOSE = re.compile(r"</(uploaded_file|evidence) ")


def _case(head: str, files: int, history: str, turns: int):
    case = _make_case_with_evidence(
        [
            _make_evidence(
                summary=f"turn {i + 1} finding",
                extract=history,
                collected_at_turn=i + 1,
                source_file_id=f"file_d0d0d0d0{i:04d}",
            )
            for i in range(3)
        ]
    )
    case.current_turn = turns + 1
    case.messages = [
        {"turn_number": t, "role": role, "content": f"{role} turn {t} " * 60}
        for t in range(1, turns + 1)
        for role in ("user", "assistant")
    ]
    ids = [f"file_60e0e0e0{i:04d}" for i in range(files)]
    for i, fid in enumerate(ids):
        case.uploaded_files.append(
            UploadedFile(
                file_id=fid,
                filename=f"f{i}.log",
                size_bytes=len(head),
                content_type="text/plain",
                uploaded_at_turn=case.current_turn,
                uploaded_at=datetime.now(UTC),
                uploaded_by="user_123",
                data_type="text",
                structural_index=head,
            )
        )
    return case, ids


@pytest.mark.parametrize("budget", [2600, 6000, 16000])
@pytest.mark.parametrize("turns", [2, 30])
@pytest.mark.parametrize("files", [1, 5, 30])
@pytest.mark.parametrize("history", list(HISTORIES))
@pytest.mark.parametrize("head", list(HEADS))
def test_the_allocator_never_cuts_the_evidence_block(
    head, history, files, turns, budget, caplog
):
    case, ids = _case(HEADS[head], files, HISTORIES[history], turns)

    with caplog.at_level(logging.WARNING):
        ctx = build_investigation_context(
            case,
            "why does the job fail? " * 40,
            max_tokens=budget,
            provider_name="openai",
            model_name="gpt-4",
        )

    assert not any(
        "Evidence block cut by the allocator" in r.getMessage() for r in caplog.records
    )
    evidence = ctx["evidence"]
    if not evidence:  # the starvation fallback renders its own stub slot
        return
    assert len(_OPEN.findall(evidence)) == len(_CLOSE.findall(evidence))
    missing = [fid for fid in ids if f'file_id="{fid}"' not in evidence]
    if missing:
        assert f'current_turn_count="{len(missing)}"' in evidence
        named = re.search(r'current_turn_file_ids="([^"]*)"', evidence)
        assert named and named.group(1).split() == missing[:20]
