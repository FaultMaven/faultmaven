"""The causal graph is the turn's id surface, reserved and bounded (#3395).

The schema lets the model write against the graph's ``cn_...`` and
``[hyp_...]`` ids. A turn that cannot see them restates causes as duplicate
nodes and skips its hypothesis updates. The block used to be a floor-0 variable
section ranked sixth, so it fell to the bare marker as soon as the case
outgrew the room the fixed template leaves. Past
``STATE_SUMMARY_TURN_THRESHOLD`` it was also condensed to a top-3 list with no
node ids and no per-root notes. It is now reserved within
``CAUSAL_GRAPH_MAX_TOKENS``, degrades by whole lines with ids kept last, and
shows on every DIAGNOSIS turn. MITIGATION and TREATMENT show each standing
cause's chain node ids.
"""

from __future__ import annotations

import logging

import pytest

from faultmaven.core.investigation.prompts.context_builder.assembly import (
    build_investigation_context,
)
from faultmaven.core.investigation.prompts.context_builder.budget import (
    TokenBudget,
)
from faultmaven.core.investigation.prompts.context_builder.causal_graph_block import (
    CAUSAL_GRAPH_MAX_TOKENS,
    _build_causal_graph_block,
    _graph_facts,
    _graph_lines,
    render_causal_graph,
)
from faultmaven.modules.case.domain.models.case import Case
from faultmaven.modules.case.domain.models.causal import (
    CausalNode,
    NodeState,
    NodeType,
)
from faultmaven.modules.case.domain.models.problem import InvestigationStage
from tests.unit.core.investigation.given_tools import DEFAULT_GIVEN
from tests.unit.core.investigation.prompts.contest_cases_2811 import BUDGET, build
from tests.unit.core.investigation.test_prompt_renders_hypothesis_ids import (
    _case_with_hypotheses,
)

pytestmark = pytest.mark.unit

_COUNT = TokenBudget(BUDGET).count


def _with_roots(case: Case, statement_chars: int = 40) -> Case:
    """Give each hypothesis of ``case`` a root node of its own, each statement
    ``statement_chars`` long; the root ids are ``cn_`` + the hypothesis id's
    tail."""
    case.causal_nodes = case.causal_nodes or {}
    for hid, h in case.hypotheses.items():
        nid = "cn_" + hid.removeprefix("hyp_")
        case.causal_nodes[nid] = CausalNode(
            node_id=nid,
            statement=(f"root of {hid} " + "detail " * statement_chars)[
                :statement_chars
            ],
            node_type=NodeType.ROOT,
            node_state=NodeState.CANDIDATE,
            belief=0.3,
            actionable=True,
            generated_at_turn=1,
        )
        h.root_node_id = nid
    return case


def _ids(case: Case) -> list[str]:
    return list(case.hypotheses) + [
        nid for nid, n in case.causal_nodes.items() if n.node_type.value != "problem"
    ]


def _hyp_ids(n: int) -> list[str]:
    return [f"hyp_{i:012x}" for i in range(1, n + 1)]


# ---------------------------------------------------------------------------
# The block within its cap
# ---------------------------------------------------------------------------


def test_a_graph_over_its_cap_keeps_every_id_within_the_cap():
    """Twenty causes with long statements pass the cap at full width. The
    block steps down to its terse tier: statements cut, every id kept, and
    the block closed."""
    case = _with_roots(_case_with_hypotheses(*_hyp_ids(20)), statement_chars=400)
    full = _build_causal_graph_block(case)
    assert _COUNT(full) > CAUSAL_GRAPH_MAX_TOKENS, "premise: over the cap"

    block = render_causal_graph(case, None, _COUNT)

    assert _COUNT(block) <= CAUSAL_GRAPH_MAX_TOKENS
    assert block.endswith("</causal_graph>")
    for oid in _ids(case):
        assert oid in block, oid


def test_a_graph_whose_ids_alone_pass_the_cap_loses_whole_lines_counted():
    """The last tier: a graph whose ids alone do not fit drops whole lines
    from its tail, says how many, and keeps its opening, its instruction and
    its closing tag."""
    case = _with_roots(_case_with_hypotheses(*_hyp_ids(80)))

    block = render_causal_graph(case, None, _COUNT)

    assert _COUNT(block) <= CAUSAL_GRAPH_MAX_TOKENS
    lines = block.split("\n")
    assert lines[0] == "<causal_graph>"
    assert lines[1].startswith("Chains built so far")
    assert lines[-1] == "</causal_graph>"
    assert "line(s) omitted for space" in lines[-2]
    # Whole lines: every line still shown is one the ids-only tier renders.
    ids_only = _graph_lines(case, _graph_facts(case, None), width=0, grouped=True)
    assert set(lines[:-2]) <= set(ids_only)
    # The head of the graph is what survives.
    assert "[hyp_000000000001]" in block


def test_a_graph_holding_only_the_problem_renders_no_block():
    """A graph with nothing but the problem node has no id the model can
    use; its 80-token preamble is not worth its reserve."""
    case = _case_with_hypotheses()
    case.causal_nodes = {
        "cn_d00000000000": CausalNode(
            node_id="cn_d00000000000",
            statement="VM fails to start",
            node_type=NodeType.PROBLEM,
            node_state=NodeState.CANDIDATE,
            belief=1.0,
            actionable=False,
            generated_at_turn=1,
        )
    }
    assert render_causal_graph(case, None, _COUNT) == ""


# ---------------------------------------------------------------------------
# Every stage carries the ids
# ---------------------------------------------------------------------------


async def test_a_long_diagnosis_prompt_keeps_the_graph_its_node_ids_and_notes():
    """Past ``STATE_SUMMARY_TURN_THRESHOLD`` a DIAGNOSIS turn used to show a
    top-3 ``<working_hypotheses>`` list: no node id and no why-open note.
    The state summary lists hypothesis ids only, so both were gone."""
    case = await build("C:held_open")
    assert case.current_stage == InvestigationStage.DIAGNOSIS, "premise"

    ctx = build_investigation_context(
        case,
        "status",
        max_tokens=BUDGET,
        given_tools=DEFAULT_GIVEN,
        use_state_summary=True,
    )

    graph = ctx["hypotheses"]
    assert graph.startswith("<causal_graph>")
    assert "cn_00000000000a [root/" in graph
    assert "its WHY is open" in graph
    assert "<working_hypotheses>" not in "\n".join(map(str, ctx.values()))


@pytest.mark.parametrize(
    "stage", [InvestigationStage.MITIGATION, InvestigationStage.TREATMENT]
)
def test_a_later_stage_lists_each_standing_causes_chain_node_ids(stage):
    """A fix names its target in ``node_ref`` by ``cn_`` id; MITIGATION and
    TREATMENT show the standing causes in place of the graph, so each one
    carries its chain's node ids. So it is once no cause work is live (#3711)."""
    from faultmaven.modules.case.domain.models.hypothesis import HypothesisState
    from faultmaven.modules.case.domain.models.progress import CauseState

    case = _with_roots(
        _case_with_hypotheses(
            "hyp_aaaaaaaaaaaa",
            "hyp_bbbbbbbbbbbb",
            stage=stage,
            likelihoods=(0.9, 0.4),
            states=(HypothesisState.VALIDATED, HypothesisState.ACTIVE),
        )
    )
    case.progress.cause_state = CauseState.IDENTIFIED

    ctx = build_investigation_context(case, "what next?", provider_name="openai")

    working = ctx["hypotheses"]
    assert working.startswith("<working_hypotheses>")
    assert "- [hyp_aaaaaaaaaaaa] cause number 0" in working
    assert "chain: cn_aaaaaaaaaaaa" in working


# ---------------------------------------------------------------------------
# Under pressure, through the assembled prompt
# ---------------------------------------------------------------------------


def test_every_id_survives_the_band_where_the_variable_sections_are_squeezed(
    monkeypatch, caplog
):
    """Sweep the prompt target from the starvation boundary up through the
    band where the sections below the conversation are cut: on every
    main-template prompt, every id the full block shows is on the prompt.

    The graph is near its cap, so the evidence block, which is sized from
    what the reserve leaves, must count it: else the allocator cuts the
    evidence block it was told was whole, and says so."""
    from faultmaven.config.settings import get_settings
    from faultmaven.core.investigation.prompts import fence
    from faultmaven.core.investigation.prompts.context_builder import assembly as cb
    from faultmaven.core.investigation.prompts.templates import assembly as tp
    from faultmaven.core.investigation.prompts.templates import fallback
    from faultmaven.core.investigation.prompts.templates.assembly import (
        get_prompt_for_case,
    )
    from tests.unit.core.investigation.test_prompt_budget_allocator import (
        MODEL,
        PROVIDER,
        _pressure_case,
    )

    monkeypatch.setattr(fence, "mint_token", lambda: "a1b2c3d4")
    monkeypatch.setattr(fallback, "mint_token", lambda: "a1b2c3d4")

    def case() -> Case:
        pressed = _pressure_case()
        donor = _with_roots(_case_with_hypotheses(*_hyp_ids(10)), statement_chars=300)
        pressed.hypotheses = donor.hypotheses
        pressed.causal_nodes = donor.causal_nodes
        return pressed

    probe = case()
    ids = _ids(probe)
    graph_tokens = _COUNT(render_causal_graph(probe, None, _COUNT))
    assert graph_tokens > CAUSAL_GRAPH_MAX_TOKENS * 0.6, "premise: a large graph"

    settings = get_settings()
    real_allocate = cb._allocate_sections
    real_fallback = tp.get_fallback_prompt_for_case
    seen: dict = {}

    def spy_allocate(**kw):
        seen["ctx"] = real_allocate(**kw)
        return seen["ctx"]

    def spy_fallback(*a, **k):
        seen["fallback"] = True
        return real_fallback(*a, **k)

    monkeypatch.setattr(cb, "_allocate_sections", spy_allocate)
    monkeypatch.setattr(tp, "get_fallback_prompt_for_case", spy_fallback)

    def assemble(target: int) -> str | None:
        """The prompt at ``target`` when the main template was emitted."""
        monkeypatch.setattr(settings.model_context, "prompt_target_tokens", target)
        seen.clear()
        prompt = get_prompt_for_case(
            case(), "why is it slow?", provider_name=PROVIDER, model_name=MODEL
        )
        return None if seen.get("fallback") else prompt

    lo, hi = 2_000, 200_000
    assert assemble(lo) is None and assemble(hi) is not None
    while hi - lo > 10:
        mid = (lo + hi) // 2
        lo, hi = (lo, mid) if assemble(mid) is not None else (mid, hi)

    caplog.set_level(logging.WARNING, logger=cb.__name__)
    main_runs = squeezed = 0
    for target in range(hi, hi + 3000, 50):
        prompt = assemble(target)
        if prompt is None:
            continue
        main_runs += 1
        for oid in ids:
            assert oid in prompt, f"{oid} missing at target={target}"
        squeezed += "entries omitted" in seen["ctx"]["investigation_journal"]

    assert main_runs >= 40
    # Positive control: the band reached is the one where the sections the
    # graph used to rank below are cut.
    assert squeezed > 0
    assert not [
        r for r in caplog.records if "Evidence block cut by the allocator" in r.message
    ]


@pytest.mark.parametrize("budget", range(2600, 9000, 200))
@pytest.mark.parametrize("files", [1, 5, 30])
@pytest.mark.parametrize("head", ["prose", "kv"])
def test_the_evidence_fit_counts_the_reserved_graph(head, files, budget, caplog):
    """The evidence block is sized from what the reserve leaves, and the
    allocator grants it whole only when both count the same reserve (#3252).
    A graph near its cap is in that reserve."""
    from tests.unit.core.investigation.test_evidence_fit_sweep_3252 import (
        HEADS,
        HISTORIES,
        _assert_fitted,
        _case,
    )

    case, ids = _case(HEADS[head], files, HISTORIES["plain"], 30)
    donor = _with_roots(_case_with_hypotheses(*_hyp_ids(12)), statement_chars=300)
    case.hypotheses = donor.hypotheses
    case.causal_nodes = donor.causal_nodes
    _assert_fitted(case, ids, budget, caplog)


# ---------------------------------------------------------------------------
# The review round (#3396)
# ---------------------------------------------------------------------------


def _held(case: Case):
    """A fold over ``case`` whose record says every root is contested and
    held open, and identification held open: each root's note is the
    contest's, the open WHY's and the ask-once exit."""
    from faultmaven.core.investigation.prompts.context_builder.narration_fold import (
        NarrationFold,
    )

    roots = sorted(n for n in case.causal_nodes if n.startswith("cn_"))
    fold = NarrationFold(case)
    outcome = fold.outcome("test")
    cause = outcome.cause.model_copy(
        update={
            "contested_root_ids": roots,
            "held_open_root_ids": roots,
            "identification_held_open": True,
        }
    )
    fold._outcome = outcome.model_copy(update={"cause": cause})
    return fold


def test_over_its_cap_a_held_graph_states_each_note_once_and_drops_none():
    """Each held root's notes are about 235 tokens of the same text. Over the
    cap they are stated once, after the chains, with the ids they apply to,
    rather than dropped: a bare ``[root/validated]`` reads as settled."""
    from faultmaven.core.investigation.narration.notices import HOLD_ASK_ONCE_EXIT
    from faultmaven.core.investigation.prompts.context_builder import (
        causal_graph_block as cgb,
    )

    case = _with_roots(_case_with_hypotheses(*_hyp_ids(6)), statement_chars=200)
    fold = _held(case)
    full = _build_causal_graph_block(case, fold)
    assert _COUNT(full) > CAUSAL_GRAPH_MAX_TOKENS, "premise: over the cap"
    assert full.count(HOLD_ASK_ONCE_EXIT) == 6, "premise: six held roots"

    block = render_causal_graph(case, fold, _COUNT)

    assert _COUNT(block) <= CAUSAL_GRAPH_MAX_TOKENS
    for note in (
        cgb._RECOVERY_NOTES[cgb._MECE_CONTESTED],
        cgb._RECOVERY_NOTES[cgb._WHY_OPEN],
        HOLD_ASK_ONCE_EXIT,
    ):
        assert block.count(note) == 1, note
    for oid in _ids(case):
        assert oid in block, oid
    assert block.endswith("</causal_graph>")


def test_a_notes_block_past_the_cap_alone_gives_way_to_a_line_naming_it():
    """The last resort, for boundedness: when the notes stated once do not
    fit beside the head, one line says they were left out for space, names
    their tags (the node lines still carry them), and keeps the caution. It
    is not ``RECOVERY_OMITTED``: the record was read."""
    case = _with_roots(_case_with_hypotheses(*_hyp_ids(3)))
    cap = 250

    block = render_causal_graph(case, _held(case), _COUNT, cap=cap)

    assert _COUNT(block) <= cap
    assert "Recovery notes omitted for space (mece_contested, why_open)" in block
    assert "do not treat a validated root as the identified cause" in block
    assert "could not be read" not in block
    assert block.endswith("</causal_graph>")


def test_each_reasons_note_is_stated_once_whatever_it_is_combined_with(
    monkeypatch,
):
    """Grouped by reason, not by a node's whole note: the open WHY's text,
    carried alone and beside two other reasons, is stated once, so the notes
    block is bounded by the reasons that exist, not by their combinations."""
    from faultmaven.core.investigation.prompts.context_builder import (
        causal_graph_block as cgb,
    )

    case = _with_roots(_case_with_hypotheses(*_hyp_ids(6)), statement_chars=300)
    roots = sorted(n for n in case.causal_nodes)
    mixes = {
        roots[0]: [cgb._WHY_OPEN],
        roots[1]: [cgb._MECE_CONTESTED, cgb._WHY_OPEN],
        roots[2]: [cgb._WHY_OPEN, cgb.BLOCK_REASON_RESTATEMENT],
        # #3382 shortened the open WHY's note; a fourth carrier keeps the
        # inline block past the cap, so the grouped one is what renders.
        roots[3]: [cgb._WHY_OPEN],
    }
    monkeypatch.setattr(cgb, "_root_recovery_reasons", lambda *_a: mixes)

    block = render_causal_graph(case, None, _COUNT)

    assert _COUNT(block) <= CAUSAL_GRAPH_MAX_TOKENS
    assert block.count(cgb._RECOVERY_NOTES[cgb._WHY_OPEN]) == 1
    assert f"[notes: {cgb._WHY_OPEN}] {', '.join(roots[:4])}" in block
    for oid in _ids(case):
        assert oid in block, oid


def test_a_terse_inline_block_that_fits_keeps_its_statements():
    """Grouping a single note costs more than it saves (a header and a tag
    per node): at each width the inline block is tried before the grouped
    one, so a graph whose terse inline render fits keeps its statements."""
    from faultmaven.core.investigation.prompts.context_builder.narration_fold import (
        NarrationFold,
    )

    case = _with_roots(_case_with_hypotheses(*_hyp_ids(20)), statement_chars=200)
    fold = NarrationFold(case)
    outcome = fold.outcome("test")
    root = sorted(case.causal_nodes)[0]
    fold._outcome = outcome.model_copy(
        update={
            "cause": outcome.cause.model_copy(
                update={"held_open_root_ids": [root], "identification_held_open": True}
            )
        }
    )
    facts = _graph_facts(case, fold)
    inline = "\n".join(_graph_lines(case, facts, width=60))
    grouped = "\n".join(_graph_lines(case, facts, width=60, grouped=True))
    cap = _COUNT(inline)
    assert _COUNT(grouped) > cap, "premise: grouping one note costs tokens"

    assert render_causal_graph(case, fold, _COUNT, cap=cap) == inline


def test_a_render_over_its_cap_reads_the_graphs_facts_once(monkeypatch):
    """The tiers format; the recovery reasons and the exclusion record (which
    reads every evidence row) are read once per render."""
    from faultmaven.core.investigation.prompts.context_builder import (
        causal_graph_block as cgb,
    )

    calls: dict[str, int] = {}

    def counted(name):
        real = getattr(cgb, name)

        def wrapper(*a, **k):
            calls[name] = calls.get(name, 0) + 1
            return real(*a, **k)

        monkeypatch.setattr(cgb, name, wrapper)

    counted("_root_recovery_reasons")
    counted("exclusion_record")
    case = _with_roots(_case_with_hypotheses(*_hyp_ids(80)))
    fold = _held(case)

    render_causal_graph(case, fold, _COUNT)

    assert calls == {"_root_recovery_reasons": 1, "exclusion_record": 1}


@pytest.mark.parametrize(
    "state", ["inquiry", "investigating", "resolved", "closed"], ids=str
)
def test_every_reserved_section_with_content_is_on_the_prompt(state, monkeypatch):
    """The reserve is room taken from the case's own sections, so a reserved
    section the state's template does not show costs room for nothing. In
    every state, each reserved section with content is on the prompt."""
    from faultmaven.core.investigation.prompts.context_builder import assembly as cb
    from faultmaven.core.investigation.prompts.templates.assembly import (
        _RESERVE_KEYS,
        get_prompt_for_case,
    )
    from faultmaven.modules.case.contracts import CaseState, WorkingConclusion
    from tests.unit.core.investigation.prompts.test_outcome_rule_2811_s2c3b import (
        _case,
    )
    from tests.unit.core.investigation.test_evidence_needs_context_block import (
        _make_need,
    )

    donor = _with_roots(_case_with_hypotheses(*_hyp_ids(10)), statement_chars=300)
    # ``_case`` builds the state by an unvalidated copy, as the store loads
    # one; the graph and an outstanding need ride along the same way.
    case = _case(CaseState(state))
    _make_need(case)
    case = case.model_copy(
        update={
            "hypotheses": donor.hypotheses,
            "causal_nodes": donor.causal_nodes,
            "working_conclusion": WorkingConclusion(
                statement="The pool is exhausted", likelihood=0.6, reasoning="r"
            ),
        }
    )
    real_allocate = cb._allocate_sections
    seen: dict = {}

    def spy(**kw):
        seen["ctx"] = real_allocate(**kw)
        return seen["ctx"]

    monkeypatch.setattr(cb, "_allocate_sections", spy)

    prompt = get_prompt_for_case(case, "what next?", given_tools=DEFAULT_GIVEN)

    shown = [k for k in _RESERVE_KEYS if seen["ctx"].get(k)]
    assert state != "investigating" or {
        "hypotheses",
        "evidence_needs",
        "working_conclusion",
    } <= set(shown), "positive control"
    for key in shown:
        assert seen["ctx"][key] in prompt, key


def test_a_noted_root_on_two_chains_carries_its_tag_on_both_lines(monkeypatch):
    """A root shared by two chains renders on each; each of its lines names
    its notes' entry, which lists its id once."""
    from faultmaven.core.investigation.prompts.context_builder import (
        causal_graph_block as cgb,
    )

    case = _with_roots(_case_with_hypotheses(*_hyp_ids(2)))
    r1, r2 = sorted(case.causal_nodes)
    h1, h2 = case.hypotheses.values()
    h1.path, h2.path = [r1], [r2, r1]
    monkeypatch.setattr(
        cgb, "_root_recovery_reasons", lambda *_a: {r1: [cgb._WHY_OPEN]}
    )

    lines = _graph_lines(case, _graph_facts(case, None), width=60, grouped=True)

    shared = [ln for ln in lines if ln.lstrip().startswith(r1)]
    assert len(shared) == 2, "premise: the root renders on both chains"
    assert all(ln.endswith(f"[notes: {cgb._WHY_OPEN}]") for ln in shared)
    assert f"[notes: {cgb._WHY_OPEN}] {r1} —" in "\n".join(lines)
