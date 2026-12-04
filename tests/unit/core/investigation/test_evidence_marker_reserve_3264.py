"""#3264: the omission marker's room for this turn's file ids is set aside
only when a file is left out, and once.

The renderer reserved it before knowing whether a file would be left out, so
a stub that fit the head limit was left out (counted and named) when the limit
had no room for the reserve too; and on the evidence path, where the block's
accounting already holds the marker counting alone, it counted a second, full
marker when this turn's files were left out, which took that room from the
later tiers.
"""

from __future__ import annotations

import random
import re

import pytest

from faultmaven.core.investigation.prompts.context_builder.evidence import (
    _omitted_marker,
    _open_evidence_collected,
    _render_evidence_block,
    _render_orphan_file_block,
)
from faultmaven.core.investigation.prompts.fence import PromptFence, mint_token
from faultmaven.core.investigation.prompts.templates.tool_text import NO_TOOLS
from tests.unit.core.investigation.test_evidence_fit_sweep_3252 import HEADS, _case

pytestmark = pytest.mark.unit


def _tokens(text: str) -> int:
    return -(-len(text) // 4)


def _render(case, fence, budget, head_limit):
    return _render_evidence_block(
        case, fence, token_budget=budget, head_limit=head_limit, measure=_tokens
    )


@pytest.mark.parametrize("rows", [0, 3])
def test_a_stub_that_fits_the_head_limit_is_rendered(rows):
    """One file this turn: its stub renders from the head limit that holds
    the envelope, the stub and the marker as it stands (none without other
    items; counting alone beside evidence rows), not the marker naming it."""
    case, (file_id,) = _case(HEADS["prose"], 1, "H" * 600, 2, rows=rows)
    fence = PromptFence(mint_token())
    (uf,) = [f for f in case.uploaded_files if f.file_id == file_id]
    stub = _render_orphan_file_block(
        uf, {}, case.current_turn, summary_only=True, fence=fence, given=NO_TOOLS
    )
    n_items = len(case.evidence) + len(case.uploaded_files)
    counting = _omitted_marker(fence, n_items, [], NO_TOOLS) if rows else ""
    close = fence.close("evidence_collected")
    limit = (
        _tokens(_open_evidence_collected(fence))
        + _tokens(stub)
        + _tokens(close + counting)
    )

    assert f'file_id="{file_id}"' in _render(case, fence, 4000, limit)
    if not rows:  # the exact threshold: one token less leaves it out
        out = _render(case, fence, 4000, limit - 1)
        assert f'file_id="{file_id}"' not in out
        assert f'current_turn_file_ids="{file_id}"' in out


def test_this_turns_files_left_out_leave_the_later_tiers_their_room():
    """With this turn's files left out, a row is left out of the later tiers
    only when it does not fit: the room left is less than a row. The second
    marker counted left about one counts-only marker unused, more than a row
    at some budgets."""
    _evidence_row = re.compile(r"<evidence [\s\S]*?</evidence [^>]*>\n?")
    for budget in range(2400, 2700, 13):
        case, ids = _case(HEADS["prose"], 3, "short history line " * 3, 2, rows=80)
        out = _render(case, PromptFence(mint_token()), budget, 200)
        rows = _evidence_row.findall(out)

        assert any(f'file_id="{fid}"' not in out for fid in ids)  # the premise
        assert len(rows) < 80
        assert _tokens(out) <= budget
        assert budget - _tokens(out) < max(map(_tokens, rows)), budget


def test_a_stub_beside_one_left_out_has_the_marker_reserved_once():
    """Two files this turn, no evidence rows: the first stub renders from the
    head limit that holds the envelope, its stub, and the close with a marker
    naming this turn's files (sized for all of them: which are left out is
    known only after the fit), counted once."""
    case, ids = _case(HEADS["prose"], 2, "H" * 600, 2, rows=0)
    fence = PromptFence(mint_token())
    first = next(f for f in case.uploaded_files if f.file_id == ids[0])
    stub = _render_orphan_file_block(
        first, {}, case.current_turn, summary_only=True, fence=fence, given=NO_TOOLS
    )
    naming = fence.close("evidence_collected") + _omitted_marker(
        fence, 0, ids, NO_TOOLS
    )
    limit = _tokens(_open_evidence_collected(fence)) + _tokens(stub) + _tokens(naming)

    out = _render(case, fence, 4000, limit)

    assert f'file_id="{ids[0]}"' in out
    assert f'current_turn_file_ids="{ids[1]}"' in out


@pytest.mark.parametrize("rows", [8, 0])
@pytest.mark.parametrize(
    "head, head_len, history, budget, msg_reps",
    [("prose", 919, "x " * 154, 941, 27), ("cjk", 2413, "x " * 110, 1045, 23)],
    ids=["prose-941", "cjk-1045"],
)
def test_the_marker_naming_the_files_left_out_fits_the_room_set_aside(
    head, head_len, history, budget, msg_reps, rows, caplog, monkeypatch
):
    """File ids as production mints them (``file_`` and 12 hex digits) cost
    different token counts: the room is set aside for this turn's first
    files, and the ids named are the files left out, settled within it, so
    the allocator never cuts the block. Where its cap is its head limit (a
    small section budget), a marker over that room was cut away, and this
    turn's files left out were then neither rendered nor counted (review of
    #3264). On both paths: with evidence rows and without."""
    import logging

    from faultmaven.core.investigation.prompts import fence
    from faultmaven.core.investigation.prompts.context_builder.assembly import (
        build_investigation_context,
    )

    rnd = random.Random(3264)
    # The fence token moves the token counts: seeded, so the run is the same.
    monkeypatch.setattr(fence, "mint_token", lambda: f"{rnd.getrandbits(32):08x}")
    for _ in range(6):
        case, ids = _case(HEADS[head][:head_len], 40, history, 2, rows=rows)
        # The first files' ids cheap, the rest as costly as production's get:
        # the files left out are the later ones.
        minted = {
            fid: f"file_{i:012d}" if i < 20 else f"file_{rnd.getrandbits(48):012x}"
            for i, fid in enumerate(ids)
        }
        for uf in case.uploaded_files:
            uf.file_id = minted.get(uf.file_id, uf.file_id)
        with caplog.at_level(logging.WARNING):
            for _ in range(8):
                build_investigation_context(
                    case,
                    "why does the job fail? " * msg_reps,
                    max_tokens=budget,
                    provider_name="openai",
                    model_name="gpt-4",
                )
        cut = [
            r.getMessage()
            for r in caplog.records
            if "Evidence block cut by the allocator" in r.getMessage()
        ]
        caplog.clear()
        assert not cut, cut
