"""#3252: the evidence block is fitted to the bounds the allocator grants, so
the allocator never cuts it, across head density, history density, file
count, conversation length and budget.

Every element the block renders is closed, and every file uploaded this turn
is rendered or counted (and, among the first 20, named while the room set
aside for their ids holds them) in the omitted marker as this turn's.
"""

from __future__ import annotations

import logging
import random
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


def _case(head: str, files: int, history: str, turns: int, rows: int = 3):
    case = _make_case_with_evidence(
        [
            _make_evidence(
                summary=f"turn {i + 1} finding",
                extract=history,
                collected_at_turn=i + 1,
                source_file_id=f"file_d0d0d0d0{i:04d}",
            )
            for i in range(rows)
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


def _assert_fitted(
    case,
    ids,
    budget,
    caplog,
    message="why does the job fail? " * 40,
    every_id_shown=True,
):
    with caplog.at_level(logging.WARNING):
        ctx = build_investigation_context(
            case,
            message,
            max_tokens=budget,
            provider_name="openai",
            model_name="gpt-4",
        )

    assert not any(
        "Evidence block cut by the allocator" in r.getMessage() for r in caplog.records
    )
    caplog.clear()
    evidence = ctx["evidence"]
    if not evidence:  # the starvation fallback renders its own stub slot
        return
    assert len(_OPEN.findall(evidence)) == len(_CLOSE.findall(evidence))
    missing = [fid for fid in ids if f'file_id="{fid}"' not in evidence]
    if missing:
        assert f'current_turn_count="{len(missing)}"' in evidence
        named = re.search(r'current_turn_file_ids="([^"]*)"', evidence)
        shown = named.group(1).split() if named else []
        assert shown == missing[: 20 if every_id_shown else len(shown)]


@pytest.mark.parametrize("budget", [2600, 6000, 16000])
@pytest.mark.parametrize("turns", [2, 30])
@pytest.mark.parametrize("files", [1, 5, 30])
@pytest.mark.parametrize("history", list(HISTORIES))
@pytest.mark.parametrize("head", list(HEADS))
def test_the_allocator_never_cuts_the_evidence_block(
    head, history, files, turns, budget, caplog
):
    case, ids = _case(HEADS[head], files, HISTORIES[history], turns)
    _assert_fitted(case, ids, budget, caplog)


@pytest.mark.parametrize("budget", range(560, 1000, 20))
@pytest.mark.parametrize("files", [1, 5, 30])
@pytest.mark.parametrize("head", ["prose", "kv"])
def test_a_head_limit_too_small_for_a_stub_and_twenty_ids_is_not_cut(
    head, files, budget, caplog
):
    """A section budget of a few hundred tokens: the first stub of this turn
    was kept past the head limit, and the marker reserved room for 20 ids
    the limit did not hold, so the allocator cut the block through the
    marker (review of #3255). No stub passes the limit now, and the marker
    names as many ids as fit, with every count."""
    case, ids = _case(HEADS[head], files, HISTORIES["plain"], 2)
    _assert_fitted(case, ids, budget, caplog, every_id_shown=False)


@pytest.mark.parametrize("budget", [2600, 3200])
def test_a_case_without_evidence_names_this_turns_files_left_out(budget, caplog):
    """With no Evidence rows, this turn's files past the cap but within the
    head limit: the ids settled for them were shrunk again against the cap
    by the earlier turns' pass, so they were counted but not named (review
    of #3255). Forty files, so some are left out whatever the fence token
    measures: at thirty, all of them can fit once the marker's room is set
    aside only for a file left out (#3264)."""
    case, ids = _case(HEADS["prose"], 40, HISTORIES["plain"], 2, rows=0)
    _assert_fitted(case, ids, budget, caplog)
    assert 'current_turn_count="' in _evidence(case, budget)


def _evidence(case, budget):
    return build_investigation_context(
        case,
        "why does the job fail? " * 40,
        max_tokens=budget,
        provider_name="openai",
        model_name="gpt-4",
    )["evidence"]


def _hex_log() -> str:
    rng = random.Random(1)
    return "".join(
        f"ts=2026-12-0{i % 9 + 1}T00:{i % 60:02d} req={rng.getrandbits(48):012x}"
        f" span={rng.getrandbits(32):08x} status=503\n"
        for i in range(200)
    )


class _Frozen(datetime):
    """A fixed clock: a stamped log renders its ``age``, so the edge below
    moves with the wall clock."""

    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 10, 12, 0, tzinfo=tz)


def test_a_head_within_the_cap_whose_block_is_past_it_is_granted_whole(
    caplog, monkeypatch
):
    """A head at or under the cap, with the close tag and the marker taking
    the block past it, was cut at the head and this turn's files lost
    (review of #3255): stepped a character at a time across that edge, which
    the allocator's old condition cut at five of these lengths."""
    from faultmaven.core.investigation.prompts.context_builder import evidence

    monkeypatch.setattr(evidence, "datetime", _Frozen)
    log = _hex_log()
    for length in range(4030, 4125):
        case, ids = _case(log[:length], 3, HISTORIES["plain"], 2)
        _assert_fitted(case, ids, 4500, caplog)


@pytest.mark.parametrize("budget", [2000, 3000, 3800])
def test_a_raised_item_cap_never_bounds_the_block_past_the_section_budget(
    budget, monkeypatch, caplog
):
    """With ``EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM`` raised, one item can be
    more than the section budget; the bounds stay within it (review of
    #3255)."""
    from faultmaven.core.investigation.prompts.context_builder import (
        assembly,
        evidence,
    )

    for module in (assembly, evidence):
        monkeypatch.setattr(module, "EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM", 16000)
    case, ids = _case(HEADS["prose"], 5, HISTORIES["plain"], 2)
    _assert_fitted(case, ids, budget, caplog)


def test_smallest_first_is_chosen_in_measured_tokens():
    """With room for one in full, the file that costs fewer tokens is it, not
    the one with fewer characters (review of #3255)."""
    from faultmaven.core.investigation.prompts.context_builder.evidence import (
        _render_files_fitted,
    )
    from faultmaven.core.investigation.prompts.fence import PromptFence, mint_token
    from tests.unit.core.investigation.given_tools import NO_TOOLS

    def measure(text: str) -> int:  # one a CJK character, a quarter an ASCII one
        return sum(1 if ord(ch) > 0x2000 else 0.25 for ch in text).__ceil__()

    dense, _ = _case(HEADS["cjk"][:1000], 1, HISTORIES["plain"], 2)
    cheap, _ = _case("The pods restarted. " * 150, 1, HISTORIES["plain"], 2)
    files = [dense.uploaded_files[-1], cheap.uploaded_files[-1]]
    files[1].file_id = "file_60e0e0e09999"

    text, left_out, _ = _render_files_fitted(
        files,
        0,
        None,
        {},
        dense.current_turn,
        PromptFence(mint_token()),
        NO_TOOLS,
        measure,
        one_in_full=True,
    )

    assert left_out == []
    assert "The pods restarted." in text
    assert HEADS["cjk"][:50] not in text
