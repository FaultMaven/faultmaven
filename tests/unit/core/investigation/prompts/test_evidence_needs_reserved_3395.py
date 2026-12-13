"""``<evidence_needs>`` is reserved within its own cap (#3395, recommendation 3).

The block carries the ``eneed_`` and ``ev_`` ids the schema updates by id. As
a floor-0 variable section it was the first thing pressure dropped, the same
loss #3395 fixed for the causal graph. It is now reserved within
``EVIDENCE_NEEDS_MAX_TOKENS``, and over that cap it is re-rendered tighter,
never cut: no motivator lines, then texts cut to 60 characters, then fewer
entries per section, the rest counted on the block's overflow lines.
"""

from __future__ import annotations

import logging
import re

import pytest

from faultmaven.core.investigation.narration.evidence_needs import (
    _EXHAUSTED_SECTION_HEADER,
    CHECKLIST_OMITTED,
    render_evidence_needs,
)
from faultmaven.core.investigation.narration.fix_verification import (
    CaseIdentity,
    content_by_id,
)
from faultmaven.core.investigation.prompts.context_builder import evidence_needs as en
from faultmaven.core.investigation.prompts.context_builder.budget import TokenBudget
from faultmaven.core.investigation.prompts.context_builder.evidence_needs import (
    EVIDENCE_NEEDS_MAX_TOKENS,
    _build_evidence_needs_block,
)
from faultmaven.core.investigation.prompts.context_builder.narration_fold import (
    NarrationFold,
)
from faultmaven.modules.case.contracts import (
    Case,
    InvestigationStage,
    NeedPriority,
    NeedPurpose,
)
from tests.unit.core.investigation.test_evidence_ask_decay import _need
from tests.unit.core.investigation.test_evidence_needs_context_block import (
    _make_case,
    _make_evidence,
    _make_need,
)

_COUNT = TokenBudget(32_000).count
_HYPS = ["hyp_0000000000a1", "hyp_0000000000a2"]


def _text(i: int, chars: int) -> str:
    return f"need {i:02d} " + "x" * max(0, chars - 8)


def _fill(
    case: Case,
    *,
    outstanding: int = 0,
    stopped: int = 0,
    rows: int = 0,
    causal: int = 0,
    chars: int = 120,
) -> Case:
    """Add symptom needs, causal needs, stopped asks and checklist rows."""
    for i in range(outstanding):
        _make_need(case, request_text=_text(i, chars), priority=NeedPriority.HIGH)
    for i in range(causal):
        _make_need(
            case,
            purpose=NeedPurpose.CAUSAL_VERIFICATION,
            request_text=_text(50 + i, chars),
            motivating_hypothesis_ids=_HYPS,
        )
    for i in range(stopped):
        # Asked twice before the current turn: the engine stopped surfacing it.
        _need(
            case,
            asked_on=[1, 2],
            request_text=_text(100 + i, chars),
            motivating_hypothesis_ids=_HYPS,
        )
    for i in range(rows):
        _make_evidence(case, summary=_text(200 + i, chars))
    return case


def _ids(block: str, prefix: str) -> list[str]:
    return re.findall(rf"\[({prefix}_[0-9a-z]+)\]", block)


def _overflow(block: str, what: str) -> int:
    found = re.search(rf"…and (\d+) more {what}", block)
    return int(found.group(1)) if found else 0


def _whole(block: str) -> bool:
    """A rendered shape of the block (never a head cut), or the marker."""
    return block == "[...]" or (
        block.startswith("<evidence_needs>") and block.endswith("</evidence_needs>")
    )


def _render(case: Case, **shape) -> str:
    """The block rendered at one shape, outside the ladder (no checklist)."""
    return render_evidence_needs(
        CaseIdentity.of(case),
        lambda item_id: content_by_id(case, item_id),
        NarrationFold(case).needs,
        (),
        **shape,
    )


# ---------------------------------------------------------------------------
# The block within its cap
# ---------------------------------------------------------------------------


def test_the_worst_case_fits_its_cap_and_counts_every_entry_it_leaves_out():
    """Fifteen entries in each of the three sections, at the full text width:
    about 2,900 tokens uncapped. Within the cap, each section still shows an
    entry with its id, the STOPPED header is whole, and each overflow line
    counts exactly the entries not shown."""
    case = _fill(
        _make_case(stage=InvestigationStage.MITIGATION),
        outstanding=15,
        stopped=15,
        rows=15,
    )
    uncapped = _build_evidence_needs_block(case, None, _COUNT, cap=10**9)
    assert _COUNT(uncapped) > 2 * EVIDENCE_NEEDS_MAX_TOKENS, "premise"

    block = _build_evidence_needs_block(case, None, _COUNT)

    assert _COUNT(block) <= EVIDENCE_NEEDS_MAX_TOKENS
    assert "\n".join(_EXHAUSTED_SECTION_HEADER) in block
    stopped_at = block.index(_EXHAUSTED_SECTION_HEADER[0])
    checklist_at = block.index("Re-verification checklist")
    outstanding = _ids(block[:stopped_at], "eneed")
    stopped = _ids(block[stopped_at:checklist_at], "eneed")
    rows = _ids(block[checklist_at:], "ev")
    assert outstanding and stopped and rows
    assert _overflow(block, "outstanding") == 15 - len(outstanding)
    assert _overflow(block, "suppressed") == 15 - len(stopped)
    assert _overflow(block, "re-verification") == 15 - len(rows)


def test_below_its_cap_the_block_is_the_full_render():
    """Every stored block (at most 583 tokens) renders exactly as before."""
    case = _fill(_make_case(), outstanding=3, causal=2, stopped=2)

    block = _build_evidence_needs_block(case, None, _COUNT)

    assert _COUNT(block) <= EVIDENCE_NEEDS_MAX_TOKENS
    assert block == _build_evidence_needs_block(case, None, _COUNT, cap=10**9)
    assert "motivated_by: [hyp_0000000000a1, hyp_0000000000a2]" in block


@pytest.mark.parametrize(
    "shape",
    [
        dict(motivators=False, width=120, entries=15),
        dict(motivators=False, width=60, entries=15),
    ],
    ids=["no-motivators", "terse"],
)
def test_the_ladder_takes_the_first_shape_that_fits(shape):
    """A block that fits without its motivator lines keeps its full texts
    and every entry; one that fits with texts cut to 60 keeps every entry."""
    case = _fill(_make_case(), outstanding=12, causal=3, stopped=4)
    want = _render(case, **shape)

    block = _build_evidence_needs_block(case, None, _COUNT, cap=_COUNT(want))

    assert block == want
    assert _overflow(block, "outstanding") == 0


def test_a_lower_entry_count_still_counts_the_causal_needs_held_back():
    """The surface cap shows at most three causal asks; the rest are counted
    on the overflow line. Lowering the entries per section keeps that count
    true: every outstanding need not shown is counted."""
    case = _fill(_make_case(), outstanding=15, causal=8, chars=120)

    block = _build_evidence_needs_block(case, None, _COUNT, cap=250)

    shown = _ids(block, "eneed")
    assert len(shown) < 15, "premise: the ladder lowered the entry count"
    assert _overflow(block, "outstanding") == 23 - len(shown)


@pytest.mark.parametrize("cap", [300, 450, 600, 800, 10**9])
def test_a_checklist_that_could_not_be_read_says_so_at_every_rung(cap, monkeypatch):
    def unreadable(self, block):
        raise RuntimeError("record does not fold")

    monkeypatch.setattr(NarrationFold, "outcome", unreadable)
    case = _fill(
        _make_case(stage=InvestigationStage.MITIGATION), outstanding=15, stopped=15
    )

    block = _build_evidence_needs_block(case, None, _COUNT, cap=cap)

    # Any shape the ladder renders keeps it; below every shape, the marker.
    assert CHECKLIST_OMITTED in block or block == "[...]"


def test_an_over_cap_render_reads_the_pool_the_record_and_the_fresh_rows_once(
    monkeypatch,
):
    from faultmaven.core.investigation.narration import needs as needs_module

    case = _fill(
        _make_case(stage=InvestigationStage.MITIGATION),
        outstanding=15,
        stopped=15,
        rows=15,
    )
    calls = {"pool": 0, "record": 0, "fresh": 0}

    def counted(name, real):
        def wrapper(*a, **k):
            calls[name] += 1
            return real(*a, **k)

        return wrapper

    monkeypatch.setattr(
        needs_module.NeedsView,
        "of",
        staticmethod(counted("pool", needs_module.NeedsView.of)),
    )
    monkeypatch.setattr(
        NarrationFold, "outcome", counted("record", NarrationFold.outcome)
    )
    monkeypatch.setattr(
        en, "_uncited_symptom_rows", counted("fresh", en._uncited_symptom_rows)
    )

    block = _build_evidence_needs_block(case, None, _COUNT)

    assert _COUNT(block) <= EVIDENCE_NEEDS_MAX_TOKENS
    assert calls == {"pool": 1, "record": 1, "fresh": 1}


# ---------------------------------------------------------------------------
# Reserved in the prompt
# ---------------------------------------------------------------------------


def _pressed(**fill) -> Case:
    from tests.unit.core.investigation.test_prompt_budget_allocator import (
        _pressure_case,
    )

    return _fill(_pressure_case(), **fill)


class _Prompts:
    """Assemble one case's prompt at a target, noting the fallback."""

    def __init__(self, monkeypatch):
        from faultmaven.config.settings import get_settings
        from faultmaven.core.investigation.prompts import fence
        from faultmaven.core.investigation.prompts.context_builder import (
            assembly as cb,
        )
        from faultmaven.core.investigation.prompts.templates import assembly as tp
        from faultmaven.core.investigation.prompts.templates import fallback

        monkeypatch.setattr(fence, "mint_token", lambda: "a1b2c3d4")
        monkeypatch.setattr(fallback, "mint_token", lambda: "a1b2c3d4")
        self._mp, self._settings, self.seen = monkeypatch, get_settings(), {}
        real_allocate, real_fallback = (
            cb._allocate_sections,
            tp.get_fallback_prompt_for_case,
        )

        def spy_allocate(**kw):
            self.seen["ctx"] = real_allocate(**kw)
            return self.seen["ctx"]

        def spy_fallback(*a, **k):
            self.seen["fallback"] = True
            return real_fallback(*a, **k)

        monkeypatch.setattr(cb, "_allocate_sections", spy_allocate)
        monkeypatch.setattr(tp, "get_fallback_prompt_for_case", spy_fallback)

    def at(self, make, target: int, message: str = "why is it slow?") -> str | None:
        """The prompt at ``target`` when the main template was emitted."""
        from faultmaven.core.investigation.prompts.templates.assembly import (
            get_prompt_for_case,
        )
        from tests.unit.core.investigation.test_prompt_budget_allocator import (
            MODEL,
            PROVIDER,
        )

        self._mp.setattr(self._settings.model_context, "prompt_target_tokens", target)
        self.seen.clear()
        prompt = get_prompt_for_case(
            make(), message, provider_name=PROVIDER, model_name=MODEL
        )
        return None if self.seen.get("fallback") else prompt

    def boundary(self, make, message: str = "why is it slow?") -> int:
        """The smallest target (to 10 tokens) that emits the main template."""
        lo, hi = 2_000, 200_000
        assert self.at(make, lo, message) is None
        assert self.at(make, hi, message) is not None
        while hi - lo > 10:
            mid = (lo + hi) // 2
            fits = self.at(make, mid, message) is not None
            lo, hi = (lo, mid) if fits else (mid, hi)
        return hi


def test_every_shown_id_survives_the_band_where_the_variable_sections_are_squeezed(
    monkeypatch, caplog
):
    """From the starvation boundary up through the band where the sections
    below the conversation are cut, every id the block shows, and the whole
    STOPPED header, are on every main-template prompt."""
    from faultmaven.core.investigation.prompts.context_builder import assembly as cb

    base = _pressed(outstanding=6, causal=3, stopped=3)

    def make() -> Case:
        return base.model_copy(deep=True)  # the same need ids on every build

    block = _build_evidence_needs_block(make(), None, _COUNT)
    ids = _ids(block, "eneed")
    assert len(ids) == 12 and _COUNT(block) > 300, "premise: a whole, sizeable block"
    prompts = _Prompts(monkeypatch)

    caplog.set_level(logging.WARNING, logger=cb.__name__)
    main_runs = squeezed = whole = 0
    for target in range(prompts.boundary(make), prompts.boundary(make) + 3000, 50):
        prompt = prompts.at(make, target)
        if prompt is None:
            continue
        main_runs += 1
        shown = prompts.seen["ctx"]["evidence_needs"]
        assert _whole(shown) and shown in prompt, f"target={target}"
        if shown == block:
            whole += 1
            assert all(oid in prompt for oid in ids)
            assert "\n".join(_EXHAUSTED_SECTION_HEADER) in prompt
        squeezed += "entries omitted" in prompts.seen["ctx"]["investigation_journal"]

    assert main_runs >= 40 and whole >= main_runs - 25
    assert squeezed > 0, "positive control: the band cuts the journal"
    assert not [
        r for r in caplog.records if "Evidence block cut by the allocator" in r.message
    ]


def _with_and_without_needs(**fill):
    """One pressed case with needs and the same case without them: the same
    need ids on every build (deep copies of one case)."""
    base = _pressed(**fill)
    bare = base.model_copy(deep=True)
    bare.evidence_needs = []
    return (lambda: base.model_copy(deep=True)), (lambda: bare.model_copy(deep=True))


def test_the_block_never_moves_the_fallback_boundary(monkeypatch):
    """A turn that gets the main template without the needs block gets it
    with the block: near the boundary the block gives way, re-rendered on a
    lower rung (its shown ids kept) or reduced to the marker, before the case
    falls back. Starved without the block too, the turn falls back as before."""
    with_needs, without = _with_and_without_needs(outstanding=10, stopped=4)
    full = _build_evidence_needs_block(with_needs(), None, _COUNT)
    assert _COUNT(full) > 500, "premise: a block near its cap"
    prompts = _Prompts(monkeypatch)
    boundary = prompts.boundary(without)

    gave_way = 0
    for target in range(boundary, boundary + _COUNT(full) + 100, 10):
        prompt = prompts.at(with_needs, target)
        assert prompt is not None, f"fallback at target={target}"
        block = prompts.seen["ctx"]["evidence_needs"]
        assert block in prompt
        assert _whole(block), block
        if block != full:
            gave_way += 1
    assert gave_way > 0, "positive control: the band is where the block gives way"
    assert prompts.at(with_needs, boundary - 50) is None


@pytest.mark.parametrize("budget", range(2600, 9000, 200))
@pytest.mark.parametrize("files", [1, 5, 30])
@pytest.mark.parametrize("head", ["prose", "kv"])
def test_the_evidence_fit_counts_the_reserved_needs(head, files, budget, caplog):
    """The evidence block is sized from what the reserve leaves, and the
    allocator grants it whole only when both count the same reserve (#3252).
    A needs block near its cap is in that reserve."""
    from tests.unit.core.investigation.test_evidence_fit_sweep_3252 import (
        HEADS,
        HISTORIES,
        _assert_fitted,
        _case,
    )

    case, ids = _case(HEADS[head], files, HISTORIES["plain"], 30)
    _fill(case, outstanding=8, causal=3, stopped=3)
    assert (
        _COUNT(_build_evidence_needs_block(case, None, _COUNT))
        > EVIDENCE_NEEDS_MAX_TOKENS * 0.6
    ), "premise: a block near its cap"
    _assert_fitted(case, ids, budget, caplog)


def test_at_a_cap_only_the_one_entry_shape_fits_the_block_fits_it():
    """The ladder ends at one entry per section, which bounds the block by
    construction: no cap it is given is passed while that shape fits."""
    case = _fill(_make_case(), outstanding=15, stopped=15)
    last = _render(case, motivators=False, width=60, entries=1)

    block = _build_evidence_needs_block(case, None, _COUNT, cap=_COUNT(last))

    assert block == last
    assert "\n".join(_EXHAUSTED_SECTION_HEADER) in block


# ---------------------------------------------------------------------------
# The review of #3399: slots at a lowered count, and the ids it hides
# ---------------------------------------------------------------------------


def _outstanding_lines(block: str) -> list[str]:
    head = block.split(_EXHAUSTED_SECTION_HEADER[0])[0]
    return [ln for ln in head.splitlines() if ln.startswith("  - [eneed_")]


def _ids_line(block: str, section_start: str = "") -> list[str]:
    part = block.split(section_start, 1)[1] if section_start else block
    found = re.search(r"ids not shown: ([^\n]*)", part)
    return found.group(1).split(", ") if found else []


@pytest.mark.parametrize("entries, causal, symptom", [(3, 1, 2), (1, 0, 1)])
def test_at_a_lowered_count_the_causal_asks_hold_at_most_half_the_slots(
    entries, causal, symptom
):
    case = _fill(_make_case(), outstanding=6, causal=3)

    shown = _outstanding_lines(
        _render(case, motivators=False, width=60, entries=entries)
    )

    assert sum("(CAUSAL" in ln for ln in shown) == causal
    assert sum("(SYMPTOM" in ln for ln in shown) == symptom


def test_with_nothing_else_waiting_the_causal_asks_take_every_slot():
    case = _fill(_make_case(), causal=3)

    shown = _outstanding_lines(_render(case, motivators=False, width=60, entries=3))

    assert len(shown) == 3


def test_at_the_full_count_every_surfaced_causal_ask_is_shown():
    case = _fill(_make_case(), outstanding=14, causal=3)

    block = _render(case)

    shown = _outstanding_lines(block)
    assert sum("(CAUSAL" in ln for ln in shown) == 3 and len(shown) == 15
    assert "ids not shown" not in block


def test_the_ids_line_names_exactly_what_the_lowered_count_hides():
    """The ids the full shape shows and the rung does not; never the needs
    past the full count, nor the causal asks the surface cap held back."""
    case = _fill(_make_case(), outstanding=20, causal=8)
    full = set(_ids(_render(case), "eneed"))
    low = _render(case, motivators=False, width=60, entries=3)

    shown = {ln.split("]")[0].split("[")[1] for ln in _outstanding_lines(low)}

    assert set(_ids_line(low)) == full - shown
    assert len(full - shown) == 12


@pytest.mark.parametrize("stopped", [5, 18])
def test_a_stopped_section_at_one_entry_lists_the_other_ids_it_would_show(stopped):
    """Only those the full shape shows: an ask past the full count stays
    counted, unlisted, as on main."""
    case = _fill(_make_case(), stopped=stopped)
    full = _ids(_render(case), "eneed")

    block = _render(case, motivators=False, width=60, entries=1)

    assert _overflow(block, "suppressed") == stopped - 1
    assert sorted(_ids(block, "eneed") + _ids_line(block)) == sorted(full)


def test_the_worst_case_keeps_every_id_on_the_block():
    case = _fill(
        _make_case(stage=InvestigationStage.MITIGATION),
        outstanding=15,
        stopped=15,
        rows=15,
    )
    every = re.findall(
        r"\[((?:eneed|ev)_[0-9a-z]+)\]",
        _build_evidence_needs_block(case, None, _COUNT, cap=10**9),
    )
    assert len(every) == 45, "premise"

    block = _build_evidence_needs_block(case, None, _COUNT)

    assert _COUNT(block) <= EVIDENCE_NEEDS_MAX_TOKENS
    for oid in every:
        assert oid in block, oid


def test_each_lower_shape_is_no_larger_than_the_one_before():
    from faultmaven.core.investigation.prompts.context_builder.evidence_needs import (
        _RUNGS,
    )

    case = _fill(_make_case(), outstanding=15, stopped=15, causal=3)
    sizes = [
        _COUNT(_render(case, motivators=m, width=w, entries=e)) for m, w, e in _RUNGS
    ]

    assert sizes == sorted(sizes, reverse=True), sizes
