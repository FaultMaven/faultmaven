"""Causal-map serialization for terminal reports.

The map is a pure function of the persisted causal graph — engine-derived,
never LLM-authored — so these tests pin the two properties that make it safe
to embed in a final report: it renders only when it informs (assurance +
structural gates), and what it renders is deterministic, well-formed mermaid
that never over-claims (solid arrows only from VALIDATED causes).

Fixtures build the real graph shape for each grade rather than patching the
assurance gate (the test_resolution_assurance_note pattern); ``_render`` hands
the renderer the grade the record's fold derives from that graph (#3216 S6b).
"""

from datetime import UTC, datetime

import pytest

from faultmaven.core.investigation.causal_map import (
    MAX_NODES,
    render_causal_map,
)
from faultmaven.core.investigation.cause_assurance import grade_cause_assurance
from faultmaven.modules.case.domain.models.case import Case
from faultmaven.modules.case.domain.models.causal import (
    CausalEdge,
    CausalNode,
    NodeEvidenceLink,
    NodeState,
    NodeType,
    ValidationMethod,
)
from faultmaven.modules.case.domain.models.conclusion import (
    ConfidenceLevel,
    RootCauseConclusion,
)
from faultmaven.modules.case.domain.models.evidence import (
    Evidence,
    EvidenceCategory,
    EvidenceSourceType,
    EvidenceStance,
)
from faultmaven.modules.case.domain.models.hypothesis import (
    Hypothesis,
    HypothesisCategory,
    HypothesisGenerationMode,
    HypothesisState,
)
from faultmaven.modules.case.domain.models.lifecycle import CaseState
from faultmaven.modules.case.domain.models.problem import InquiryData

_FILE_ID = "file_0123456789ab"

pytestmark = pytest.mark.unit


def _hex12(seed: int) -> str:
    return f"{seed:012x}"


def _root_node(
    seed: int, statement: str, *, validated: bool = False, turn: int = 1
) -> CausalNode:
    kwargs = {}
    if validated:
        kwargs = {
            "node_state": NodeState.VALIDATED,
            "validation_method": ValidationMethod.EMPIRICAL,
            "actionable": True,
            "evidence_links": [
                NodeEvidenceLink(
                    evidence_id="ev_aaaaaaaaaaaa",
                    stance=EvidenceStance.SUPPORTS,
                    reasoning="observed directly",
                    linked_at_turn=turn,
                )
            ],
        }
    return CausalNode(
        node_id=f"cn_{_hex12(seed)}",
        statement=statement,
        node_type=NodeType.ROOT,
        generated_at_turn=turn,
        **kwargs,
    )


def _render(case: Case):
    """The map under the grade the record's fold derives (``cause.grade``)."""
    return render_causal_map(case, grade_cause_assurance(case))


def _graded_case(
    nodes: list[CausalNode],
    edges: list[CausalEdge],
) -> Case:
    """A RESOLVED case carrying the given graph.

    The assurance grade follows the graph: a VALIDATED root grades
    MECHANISTIC (the map's minimum bar); an all-candidate graph leaves the
    stated conclusion at NO_ROOT.
    """
    case = Case(
        case_id="case_aa0000000001",
        user_id="user_x",
        enterprise_id="org_x",
        title="Checkout timeouts",
        description="p99 spikes on checkout.",
        state=CaseState.INVESTIGATING,
        created_at=datetime(2026, 8, 17, 10, 0, 0, tzinfo=UTC),
        inquiry=InquiryData(
            proposed_problem_statement="p99 spikes on checkout",
            problem_statement_confirmed=True,
        ),
    )
    case.root_cause_conclusion = RootCauseConclusion(
        root_cause="Connection pool exhausted",
        mechanism="pool saturation queues requests past the timeout",
        confidence_level=ConfidenceLevel.CONFIDENT,
        likelihood=0.8,
    )
    case.evidence = [
        Evidence(
            evidence_id="ev_aaaaaaaaaaaa",
            summary="pool metrics show saturation",
            primary_purpose="diagnosis",
            category=EvidenceCategory.CAUSAL_EVIDENCE,
            source_type=EvidenceSourceType.LOGS,
            source_file_id=_FILE_ID,
            collected_by="u",
            collected_at_turn=1,
            collected_at=datetime(2026, 8, 17, 11, 0, 0, tzinfo=UTC),
        )
    ]
    case.causal_nodes = {n.node_id: n for n in nodes}
    case.causal_edges = list(edges)
    terminal_at = datetime(2026, 8, 17, 12, 0, 0, tzinfo=UTC)
    object.__setattr__(case, "state", CaseState.RESOLVED)
    object.__setattr__(case, "resolved_at", terminal_at)
    object.__setattr__(case, "closed_at", terminal_at)
    return case


def _three_node_graph() -> tuple[list[CausalNode], list[CausalEdge]]:
    problem = CausalNode(
        node_id=f"cn_{_hex12(0xD)}",
        statement="API requests time out",
        node_type=NodeType.PROBLEM,
        generated_at_turn=0,
    )
    root = _root_node(0xA, "connection pool exhausted", validated=True, turn=1)
    intermediate = CausalNode(
        node_id=f"cn_{_hex12(0xB)}",
        statement="requests queue behind saturated pool",
        node_type=NodeType.INTERMEDIATE,
        generated_at_turn=2,
    )
    edges = [
        CausalEdge(
            edge_id=f"ce_{_hex12(1)}",
            cause_node_id=root.node_id,
            effect_node_id=intermediate.node_id,
            created_at_turn=1,
        ),
        CausalEdge(
            edge_id=f"ce_{_hex12(2)}",
            cause_node_id=intermediate.node_id,
            effect_node_id=problem.node_id,
            created_at_turn=2,
        ),
    ]
    return [problem, root, intermediate], edges


# ---------------------------------------------------------------- rendering


def test_renders_fenced_mermaid_for_established_cause():
    nodes, edges = _three_node_graph()
    fenced = _render(_graded_case(nodes, edges))
    assert fenced is not None
    assert fenced.startswith("```mermaid\nflowchart LR\n")
    assert fenced.endswith("\n```")
    # Problem anchor is a stadium with no state glyph; others carry glyphs.
    assert '(["API requests time out"])' in fenced
    assert '["✓ connection pool exhausted"]' in fenced
    assert '["○ requests queue behind saturated pool"]' in fenced


def test_solid_arrow_only_from_validated_cause():
    nodes, edges = _three_node_graph()
    fenced = _render(_graded_case(nodes, edges))
    lines = fenced.splitlines()
    solid = [ln for ln in lines if " --> " in ln]
    dotted = [ln for ln in lines if " -.-> " in ln]
    # validated root -> intermediate is solid; candidate intermediate -> D
    # stays dotted (the map never over-claims).
    assert len(solid) == 1 and len(dotted) == 1


def test_refuted_node_renders_struck_glyph():
    nodes, edges = _three_node_graph()
    refuted = CausalNode(
        node_id=f"cn_{_hex12(0xC)}",
        statement="network partition to the database",
        node_type=NodeType.ROOT,
        node_state=NodeState.REFUTED,
        refutation_reason="timeouts, not connection refusals",
        generated_at_turn=3,
    )
    edges = edges + [
        CausalEdge(
            edge_id=f"ce_{_hex12(3)}",
            cause_node_id=refuted.node_id,
            effect_node_id=nodes[0].node_id,
            created_at_turn=3,
        )
    ]
    fenced = _render(_graded_case(nodes + [refuted], edges))
    assert '["✗ network partition to the database"]' in fenced


def test_output_is_deterministic_across_insertion_order():
    nodes, edges = _three_node_graph()
    first = _render(_graded_case(nodes, edges))
    second = _render(_graded_case(list(reversed(nodes)), edges[::-1]))
    assert first == second


def test_labels_are_sanitized_and_truncated():
    nodes, edges = _three_node_graph()
    nodes[2] = CausalNode(
        node_id=nodes[2].node_id,
        statement='queue <depth> exceeds "safe" `limit` & ' + "x" * 120,
        node_type=NodeType.INTERMEDIATE,
        generated_at_turn=2,
    )
    fenced = _render(_graded_case(nodes, edges))
    assert "&lt;depth&gt;" in fenced
    assert "'safe'" in fenced
    assert "&amp;" in fenced
    assert "…" in fenced
    assert '"safe"' not in fenced
    assert "`" not in fenced.replace("```mermaid", "").replace("```", "")
    # No label line exceeds the cap by more than the id/shape scaffolding.
    assert all(len(ln) < 150 for ln in fenced.splitlines())


def test_hash_sequences_are_neutralized():
    # Mermaid decodes its own '#code;' escapes inside labels, so a literal
    # '#' must ship as '#35;' or '#123;' in a statement would render '{'.
    nodes, edges = _three_node_graph()
    nodes[2] = CausalNode(
        node_id=nodes[2].node_id,
        statement="parser fails at token #123; in config",
        node_type=NodeType.INTERMEDIATE,
        generated_at_turn=2,
    )
    fenced = _render(_graded_case(nodes, edges))
    assert "#35;123;" in fenced


def test_truncation_measures_raw_text_not_escaped():
    # 99 raw chars with 20 '&' — escaping inflates well past the cap, but
    # the cap must measure what the author wrote, so nothing is cut.
    nodes, edges = _three_node_graph()
    nodes[2] = CausalNode(
        node_id=nodes[2].node_id,
        statement=("A & B & C " * 10).strip(),
        node_type=NodeType.INTERMEDIATE,
        generated_at_turn=2,
    )
    fenced = _render(_graded_case(nodes, edges))
    assert "…" not in fenced
    assert fenced.count("&amp;") == 20


def test_duplicate_edges_render_once():
    nodes, edges = _three_node_graph()
    edges = edges + [
        CausalEdge(
            edge_id=f"ce_{_hex12(9)}",
            cause_node_id=edges[0].cause_node_id,
            effect_node_id=edges[0].effect_node_id,
            created_at_turn=5,
        )
    ]
    fenced = _render(_graded_case(nodes, edges))
    arrow_lines = [ln for ln in fenced.splitlines() if "->" in ln]
    assert len(arrow_lines) == 2


# ---------------------------------------------------------------- gating


def test_no_map_when_cause_not_established():
    # Same topology, but no node ever reached VALIDATED: the conclusion is
    # stated, not established (NO_ROOT) — the map must not render.
    nodes, edges = _three_node_graph()
    nodes[1] = _root_node(0xA, "connection pool exhausted", validated=False, turn=1)
    case = _graded_case(nodes, edges)
    assert _render(case) is None


def test_no_map_for_trivial_graph():
    nodes, edges = _three_node_graph()
    # Two nodes / one edge: a restated sentence, not a map.
    assert _render(_graded_case([nodes[0], nodes[1]], [edges[0]])) is None


def test_no_map_without_problem_anchor():
    nodes, edges = _three_node_graph()
    assert _render(_graded_case(nodes[1:], edges)) is None


def test_no_map_when_graph_too_dense():
    # Density counts the CONNECTED subgraph, so the filler roots must all
    # feed the problem node to blow the cap.
    nodes, edges = _three_node_graph()
    extra = [
        _root_node(0x100 + i, f"filler cause {i}", turn=4) for i in range(MAX_NODES)
    ]
    edges = edges + [
        CausalEdge(
            edge_id=f"ce_{_hex12(0x200 + i)}",
            cause_node_id=n.node_id,
            effect_node_id=nodes[0].node_id,
            created_at_turn=4,
        )
        for i, n in enumerate(extra)
    ]
    assert _render(_graded_case(nodes + extra, edges)) is None


def test_orphan_nodes_are_pruned_not_drawn():
    # A node with no rendered path into D is noise on this picture: it is
    # dropped from the drawing and does not count toward the size gates.
    nodes, edges = _three_node_graph()
    orphan = _root_node(0x77, "unrelated stray theory", turn=4)
    fenced = _render(_graded_case(nodes + [orphan], edges))
    assert fenced is not None
    assert "unrelated stray theory" not in fenced


def test_no_map_when_validated_chain_misses_problem():
    # The validated root's chain dead-ends short of D while a refuted
    # side-edge touches D: the map cannot show how the established cause
    # produced the problem, so it must not render.
    nodes, edges = _three_node_graph()
    refuted = CausalNode(
        node_id=f"cn_{_hex12(0xC)}",
        statement="network partition to the database",
        node_type=NodeType.ROOT,
        node_state=NodeState.REFUTED,
        refutation_reason="timeouts, not connection refusals",
        generated_at_turn=3,
    )
    another = CausalNode(
        node_id=f"cn_{_hex12(0xE)}",
        statement="secondary effect off the causal path",
        node_type=NodeType.INTERMEDIATE,
        generated_at_turn=3,
    )
    edges = [
        edges[0],  # validated root -> intermediate (dead-ends; never reaches D)
        CausalEdge(  # refuted root -> off-path intermediate
            edge_id=f"ce_{_hex12(5)}",
            cause_node_id=refuted.node_id,
            effect_node_id=another.node_id,
            created_at_turn=3,
        ),
        CausalEdge(  # off-path intermediate -> D: a 3-node chain into D
            edge_id=f"ce_{_hex12(6)}",
            cause_node_id=another.node_id,
            effect_node_id=nodes[0].node_id,
            created_at_turn=3,
        ),
    ]
    # The D-ancestry subgraph (D, refuted root, its intermediate) passes the
    # size gates — only the validated-root-reaches-D rule can refuse it.
    assert _render(_graded_case(nodes + [refuted, another], edges)) is None


def test_no_map_when_a_kept_label_sanitizes_empty():
    # A statement of only backticks sanitizes to nothing; a blank box in a
    # final report is worse than no map.
    nodes, edges = _three_node_graph()
    nodes[2] = CausalNode(
        node_id=nodes[2].node_id,
        statement="```",
        node_type=NodeType.INTERMEDIATE,
        generated_at_turn=2,
    )
    assert _render(_graded_case(nodes, edges)) is None


def test_no_map_when_problem_anchor_disconnected():
    # Enough nodes and resolvable edges, but no rendered edge arrives at
    # D: the symptom would float beside the chain, explaining nothing.
    nodes, edges = _three_node_graph()
    stray = CausalNode(
        node_id=f"cn_{_hex12(0xF)}",
        statement="downstream retries amplify load",
        node_type=NodeType.INTERMEDIATE,
        generated_at_turn=3,
    )
    edges = [
        edges[0],  # root -> intermediate
        CausalEdge(
            edge_id=f"ce_{_hex12(4)}",
            cause_node_id=nodes[2].node_id,
            effect_node_id=stray.node_id,
            created_at_turn=3,
        ),
    ]
    assert _render(_graded_case(nodes + [stray], edges)) is None


def test_no_map_when_edges_dangle():
    nodes, edges = _three_node_graph()
    dangling = [
        CausalEdge(
            edge_id=e.edge_id,
            cause_node_id=f"cn_{_hex12(0xEE)}",
            effect_node_id=e.effect_node_id,
            created_at_turn=e.created_at_turn,
        )
        for e in edges
    ]
    assert _render(_graded_case(nodes, dangling)) is None


# ------------------------------------------------- self-contradiction (fm#1091)


def _hypothesis_rooted_at(root_id: str, state: HypothesisState) -> Hypothesis:
    return Hypothesis(
        statement="a step's working set exceeds the runner's available RAM",
        category=HypothesisCategory.OTHER,
        generation_mode=HypothesisGenerationMode.SYSTEMATIC,
        generated_at_turn=1,
        rationale="r",
        state=state,
        refutation_reason=(
            "the log shows JVM heap pressure, not a runner-level memory event"
            if state == HypothesisState.REFUTED
            else None
        ),
        root_node_id=root_id,
    )


def test_no_map_when_a_validated_node_is_rooted_by_a_refuted_hypothesis():
    """The report's own Hypotheses section would list this cause as Refuted.
    Drawing it as the validated cause of D contradicts that in the same
    document, so the map is withheld rather than drawn (fm#1091)."""
    nodes, edges = _three_node_graph()
    case = _graded_case(nodes, edges)
    validated_root = next(n for n in nodes if n.node_state == NodeState.VALIDATED)
    hyp = _hypothesis_rooted_at(validated_root.node_id, HypothesisState.REFUTED)
    case.hypotheses = {hyp.hypothesis_id: hyp}

    assert _render(case) is None


def test_map_still_renders_when_the_rooted_hypothesis_stands():
    # The same graph with a standing hypothesis on the root renders normally —
    # the valve keys on the contradiction, not on the presence of a hypothesis.
    nodes, edges = _three_node_graph()
    case = _graded_case(nodes, edges)
    validated_root = next(n for n in nodes if n.node_state == NodeState.VALIDATED)
    hyp = _hypothesis_rooted_at(validated_root.node_id, HypothesisState.VALIDATED)
    case.hypotheses = {hyp.hypothesis_id: hyp}

    fenced = _render(case)
    assert fenced is not None
    assert "✓" in fenced


def test_refuted_hypothesis_on_an_unvalidated_node_does_not_suppress_the_map():
    # A refuted hypothesis rooted at a node the map draws as ○/✗ is not a
    # contradiction — the two axes agree, and that is the ordinary shape of a
    # case with one live cause and several disproven ones.
    nodes, edges = _three_node_graph()
    case = _graded_case(nodes, edges)
    unvalidated = next(n for n in nodes if n.node_type == NodeType.INTERMEDIATE)
    hyp = _hypothesis_rooted_at(unvalidated.node_id, HypothesisState.REFUTED)
    case.hypotheses = {hyp.hypothesis_id: hyp}

    assert _render(case) is not None


def test_no_grade_draws_no_map():
    """A record that holds no grade: no map, where its graph draws one."""
    nodes, edges = _three_node_graph()
    case = _graded_case(nodes, edges)
    assert _render(case) is not None, "premise: the graph draws a map"
    assert render_causal_map(case, None) is None
