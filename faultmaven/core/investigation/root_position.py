"""Where a root stands in the case's causal graph (pure, contracts-only).

Graph queries, not outcome derivations: which hypotheses keep a chain's root
standing, which ROOT-typed nodes a chain was deepened past, and whether a node
stands as a validated root (#2060). A leaf: it imports only the case
contracts, so the causal map reads it without reaching ``cause_assurance``
(import contract 17), and ``cause_assurance`` and ``causal_graph`` read it
without an import cycle (#3216 S6b).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from faultmaven.modules.case.contracts import HypothesisState, NodeState, NodeType

if TYPE_CHECKING:
    from faultmaven.modules.case.contracts import Case, CausalNode

__all__ = ["STANDING_HYP_STATES", "deepened_past_root_ids", "stands_as_validated_root"]

# The hypothesis states that keep a chain's root a STANDING cause: a REFUTED,
# RETIRED or INCONCLUSIVE hypothesis is not one, so a stale root under it must
# not keep grounding the case. The one definition; every reader imports it.
STANDING_HYP_STATES: frozenset[HypothesisState] = frozenset(
    {HypothesisState.ACTIVE, HypothesisState.VALIDATED}
)


def deepened_past_root_ids(case: "Case") -> set[str]:
    """The ROOT-typed nodes a chain was deepened past (#2060): on the path of a
    standing hypothesis, and the head of none. A hypothesis's head is its root,
    else, while it has none, its path's first node.

    Such a node keeps its stored type (#2036: window 0 and a later re-root back
    onto it read it), but a cause sits above it, so it is a rung to every
    reader that decides by position: the rung bar, outside the restatement
    guard, never a validated or identified root. A node any standing
    hypothesis is headed by stands as a root on every path through it; a node
    on no standing path is an orphan, a root. Only standing hypotheses confer
    position, so refuting and retiring one move it alike."""
    standing = [
        h
        for h in (getattr(case, "hypotheses", None) or {}).values()
        if h is not None and h.state in STANDING_HYP_STATES
    ]
    # A hypothesis's head is its root; a path with no root yet has its first
    # node as its head.
    rooted_at = {h.root_node_id or (h.path or [None])[0] for h in standing}
    nodes = getattr(case, "causal_nodes", None) or {}
    return {
        node_id
        for h in standing
        for node_id in h.path or ()
        if node_id not in rooted_at
        and node_id in nodes
        and nodes[node_id].node_type == NodeType.ROOT
    }


def stands_as_validated_root(node: "CausalNode", deepened: "set[str]") -> bool:
    """A validated root to every reader that asks: ROOT-typed, VALIDATED, not
    validated as a rung (``CausalNode.validated_as_rung``) and not deepened
    past (``deepened`` is ``deepened_past_root_ids``), #2060."""
    return (
        node.node_type == NodeType.ROOT
        and node.node_state == NodeState.VALIDATED
        and not node.validated_as_rung
        and node.node_id not in deepened
    )
