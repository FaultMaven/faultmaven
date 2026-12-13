"""``<working_conclusion>`` is reserved within its own cap (#3405).

Below the conversation it was a floor-0 variable section, cut on 2.7% of the
stored late turns at 32,000 after the template trim. It is now reserved within
``WORKING_CONCLUSION_MAX_TOKENS``: over that cap it is re-rendered tighter,
never cut, and the contest NOTE is kept at every shape. Near the starvation
boundary it gives way before the needs block, so it never moves the fallback
boundary.
"""

from __future__ import annotations

import hashlib

import pytest

from faultmaven.core.investigation.prompts.context_builder import assembly as cb
from faultmaven.core.investigation.prompts.context_builder.assembly import (
    CONTEST_OMITTED,
    WORKING_CONCLUSION_MAX_TOKENS,
    _render_working_conclusion,
)
from faultmaven.core.investigation.prompts.context_builder.budget import (
    _SECTION_DROPPED_MARKER,
    TokenBudget,
)
from faultmaven.core.investigation.prompts.context_builder.evidence_needs import (
    _build_evidence_needs_block,
)
from faultmaven.core.investigation.prompts.context_builder.narration_fold import (
    NarrationFold,
)
from faultmaven.modules.case.contracts import Case, WorkingConclusion
from tests.unit.core.investigation.prompts.test_evidence_needs_reserved_3395 import (
    _pressed,
    _Prompts,
)

_COUNT = TokenBudget(32_000).count


def _conclude(
    case: Case, *, statement: str = "The connection pool is exhausted", **kw
) -> Case:
    case.working_conclusion = WorkingConclusion(
        statement=statement,
        likelihood=kw.pop("likelihood", 0.72),
        reasoning=kw.pop(
            "reasoning",
            "Based on 2 supporting evidence items linked to this hypothesis "
            "(of 4 on the case).",
        ),
        supporting_evidence_ids=kw.pop("ids", ["ev_000000000001", "ev_000000000002"]),
    )
    return case


def _render(case: Case, cap: int = WORKING_CONCLUSION_MAX_TOKENS) -> str:
    return _render_working_conclusion(case, NarrationFold(case), _COUNT, cap)


def _whole(block: str) -> bool:
    """A rendered shape (never a head cut), or the marker."""
    return block == _SECTION_DROPPED_MARKER or (
        block.startswith("<working_conclusion>\n")
        and block.endswith("</working_conclusion>")
    )


def _ids(n: int) -> list[str]:
    return [f"ev_{i:012x}" for i in range(n)]


# ---------------------------------------------------------------------------
# The block within its cap
# ---------------------------------------------------------------------------


def test_below_its_cap_the_block_is_the_render_main_gave():
    case = _conclude(_pressed())

    assert _render(case) == (
        "<working_conclusion>\n"
        "STATEMENT: The connection pool is exhausted\n"
        "CONFIDENCE: 72%\n"
        "REASONING: Based on 2 supporting evidence items linked to this "
        "hypothesis (of 4 on the case).\n"
        "EVIDENCE: ev_000000000001, ev_000000000002\n"
        "</working_conclusion>"
    )


@pytest.mark.parametrize(
    "fill, kept, gone",
    [
        # Many supporting rows: five ids shown, the rest counted.
        ({"ids": _ids(40)}, ["REASONING: ", ", ev_000000000004 (+35 more)"], []),
        # And a long reasoning: it goes next.
        (
            {"ids": _ids(40), "reasoning": "because " * 120},
            ["(+35 more)"],
            ["REASONING: "],
        ),
        # A statement past the cap on its own: cut, the ids counted.
        (
            {"statement": "s" * 1000, "ids": _ids(3)},
            ["s" * 300 + " [...]", "EVIDENCE: 3 rows"],
            ["REASONING: ", "ev_"],
        ),
    ],
)
def test_over_its_cap_the_first_shape_that_fits_is_taken(fill, kept, gone):
    case = _conclude(_pressed(), **fill)
    assert _COUNT(_render(case, 10**9)) > WORKING_CONCLUSION_MAX_TOKENS, "premise"

    block = _render(case)

    assert _COUNT(block) <= WORKING_CONCLUSION_MAX_TOKENS and _whole(block)
    assert block != _SECTION_DROPPED_MARKER
    for text in kept:
        assert text in block, text
    for text in gone:
        assert text not in block, text


def test_the_contest_note_is_kept_at_every_shape(monkeypatch):
    case = _conclude(_pressed(), statement="s" * 1000, ids=_ids(40))
    monkeypatch.setattr(NarrationFold, "outcome", lambda self, _where: None)

    for cap in (10**9, WORKING_CONCLUSION_MAX_TOKENS):
        block = _render(case, cap)
        assert f"{CONTEST_OMITTED}\n</working_conclusion>" in block, cap


_IDENTIFIERS = " ".join(
    hashlib.sha256(str(i).encode()).hexdigest()[:20] for i in range(40)
)[:600]
_CJK = "连接池耗尽导致结账请求超时" * 40


@pytest.mark.parametrize("statement", [_IDENTIFIERS, _CJK], ids=["ids", "cjk"])
def test_at_its_cap_a_dense_statement_is_cut_in_the_budgets_own_count(
    statement, monkeypatch
):
    """The last shape cuts the statement to what the cap leaves, counted by
    the tokenizer in use, so a dense statement never turns the block into its
    marker at the default cap. The NOTE stays."""
    from tests.unit.core.investigation.test_prompt_budget_allocator import (
        MODEL,
        PROVIDER,
    )

    count = TokenBudget(32_000, provider_name=PROVIDER, model_name=MODEL).count
    case = _conclude(_pressed(), statement=statement, ids=_ids(12))
    monkeypatch.setattr(NarrationFold, "outcome", lambda self, _where: None)
    assert count(f"STATEMENT: {statement[:300]}\n{CONTEST_OMITTED}") > (
        WORKING_CONCLUSION_MAX_TOKENS
    ), "premise: a fixed 300-character cut does not fit"

    block = _render_working_conclusion(case, NarrationFold(case), count)

    assert block != _SECTION_DROPPED_MARKER and _whole(block)
    assert count(block) <= WORKING_CONCLUSION_MAX_TOKENS
    assert f"{CONTEST_OMITTED}\n</working_conclusion>" in block
    assert " [...]\n" in block and "EVIDENCE: 12 rows" in block


def test_a_lowered_cap_no_shape_fits_gives_the_marker():
    assert _render(_conclude(_pressed()), cap=5) == _SECTION_DROPPED_MARKER


def test_only_the_investigating_template_reserves_it(monkeypatch):
    """The other templates have no slot for it: reserved there it would take
    room and show nothing."""
    from faultmaven.core.investigation.prompts.templates.assembly import (
        get_prompt_for_case,
    )
    from faultmaven.modules.case.contracts import CaseState

    seen: dict = {}
    real = cb._allocate_sections

    def spy(**kw):
        seen["conclusion"] = kw["conclusion_str"]
        return real(**kw)

    monkeypatch.setattr(cb, "_allocate_sections", spy)
    for state in CaseState:
        case = _conclude(_pressed()).model_copy(update={"state": state})
        get_prompt_for_case(case, "what next?")
        assert bool(seen["conclusion"]) == (state == CaseState.INVESTIGATING), state


# ---------------------------------------------------------------------------
# Reserved in the prompt
# ---------------------------------------------------------------------------


def test_it_survives_the_band_where_the_variable_sections_are_squeezed(monkeypatch):
    """Above the band where it gives way (its own size over the starvation
    boundary), up through the band where the sections below the conversation
    are cut, the conclusion is whole on every main-template prompt."""
    base = _conclude(_pressed())
    full = _render(base)

    def make() -> Case:
        return base.model_copy(deep=True)

    prompts = _Prompts(monkeypatch)
    boundary = prompts.boundary(make)
    main_runs = squeezed = 0
    for target in range(boundary + _COUNT(full) + 10, boundary + 3000, 50):
        prompt = prompts.at(make, target)
        if prompt is None:
            continue
        main_runs += 1
        assert prompts.seen["ctx"]["working_conclusion"] == full, target
        assert full in prompt
        squeezed += "entries omitted" in prompts.seen["ctx"]["investigation_journal"]
    assert main_runs >= 40
    assert squeezed > 0, "positive control: the band cuts the journal"


def test_the_block_never_moves_the_fallback_boundary(monkeypatch):
    """A turn that gets the main template without the conclusion gets it with
    the conclusion: near the boundary it gives way, to a lower shape or its
    marker, before the case falls back."""
    base = _conclude(_pressed(), ids=_ids(12))
    bare = base.model_copy(deep=True)
    bare.working_conclusion = None
    full = _render(base)
    prompts = _Prompts(monkeypatch)
    boundary = prompts.boundary(lambda: bare.model_copy(deep=True))

    gave_way = 0
    for target in range(boundary, boundary + _COUNT(full) + 60, 5):
        prompt = prompts.at(lambda: base.model_copy(deep=True), target)
        assert prompt is not None, f"fallback at target={target}"
        block = prompts.seen["ctx"]["working_conclusion"]
        assert _whole(block) and block in prompt, block
        gave_way += block != full
    assert gave_way > 0, "positive control: the band is where the block gives way"
    assert prompts.at(lambda: base.model_copy(deep=True), boundary - 50) is None


def test_it_gives_way_before_the_needs_block(monkeypatch):
    """Where the turn is starved, the conclusion gives way first: the needs
    block, which carries ids the schema writes against, is lowered only once
    the conclusion is down to its marker."""
    base = _conclude(_pressed(outstanding=10, stopped=4), ids=_ids(12))
    needs = _build_evidence_needs_block(base, None, _COUNT)
    full = _render(base)
    prompts = _Prompts(monkeypatch)

    def make() -> Case:
        return base.model_copy(deep=True)

    boundary = prompts.boundary(make)
    conclusion_only = needs_lowered = 0
    for target in range(boundary, boundary + _COUNT(needs) + _COUNT(full) + 100, 5):
        if prompts.at(make, target) is None:
            continue
        ctx = prompts.seen["ctx"]
        if ctx["evidence_needs"] != needs:
            needs_lowered += 1
            assert ctx["working_conclusion"] == _SECTION_DROPPED_MARKER, target
        elif ctx["working_conclusion"] != full:
            conclusion_only += 1
    assert conclusion_only > 0 and needs_lowered > 0, "positive controls"


@pytest.mark.parametrize("budget", range(2600, 9000, 400))
@pytest.mark.parametrize("files", [1, 30])
def test_the_evidence_fit_counts_the_reserved_conclusion(files, budget, caplog):
    """The evidence block is sized from what the reserve leaves, and the
    allocator grants it whole only when both count the same reserve (#3252)."""
    from tests.unit.core.investigation.test_evidence_fit_sweep_3252 import (
        HEADS,
        HISTORIES,
        _assert_fitted,
        _case,
    )

    case, ids = _case(HEADS["prose"], files, HISTORIES["plain"], 30)
    _conclude(case, statement="s" * 600, ids=_ids(20))
    assert _COUNT(_render(case)) > WORKING_CONCLUSION_MAX_TOKENS * 0.6, "premise"
    _assert_fitted(case, ids, budget, caplog)
