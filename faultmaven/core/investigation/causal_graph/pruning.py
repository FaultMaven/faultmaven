from __future__ import annotations

from typing import TYPE_CHECKING

from faultmaven.core.investigation.cause_assurance import evidence_category_map
from faultmaven.modules.case.contracts import NodeType

from .ingestion import chain_path_to_problem
from .similarity import (
    RESTATEMENT_AMBIGUOUS,
    RESTATEMENT_STRONG,
    _substantive_overlap,
    restatement_score,
)
from .support import refuted_by_its_rows

if TYPE_CHECKING:
    from faultmaven.modules.case.contracts import Case, CausalNode, Hypothesis


def _referenced_node_ids(case: Case) -> set[str]:
    """Every node id that lies on some hypothesis path or is a hypothesis root —
    the single definition of "load-bearing" used by both the GC and the
    orphan-resolution post-pass."""
    referenced: set[str] = set()
    for h in case.hypotheses.values():
        if h.root_node_id:
            referenced.add(h.root_node_id)
        referenced.update(h.path or [])
    return referenced


def prune_abandoned_nodes(case: Case, abandoned_node_ids: list[str]) -> None:
    """Drop the nodes of a chain abandoned by a hypothesis re-root, but only the
    ones now dead — referenced by no hypothesis (as a root or on a path). The
    PROBLEM node D is never collected (it anchors every chain). Edges are pruned
    to those whose endpoints both survive, so a surviving node's connectivity is
    never severed. No-op for any node still load-bearing for another hypothesis.

    A solution acting on a dropped node has its ``node_id`` cleared: the store's
    ``ON DELETE SET NULL`` on ``solutions.node_id``, applied in memory, so the
    save never writes back an id whose row it has just deleted (#2071). A
    kinded fix attempt targeting it drops it from ``target_ids`` and keeps its
    kind, which was settled when it ran. A fix not yet kinded keeps it: the id
    is dropped once the settle kinds the fix, and a fix the settle leaves
    unkinded keeps it. A fix licensed on it drops it from ``licence_ids``
    (#2036 D2.3).
    """
    referenced = _referenced_node_ids(case)
    pruned: set[str] = set()
    for node_id in abandoned_node_ids:
        node = case.causal_nodes.get(node_id)
        if node is None or node.node_type == NodeType.PROBLEM:
            continue  # keep D; skip already-gone
        if node_id in referenced:
            continue  # still load-bearing for some hypothesis
        case.causal_nodes.pop(node_id, None)
        pruned.add(node_id)
    for solution in case.solutions:
        if solution.node_id in pruned:
            solution.node_id = None
    for action in getattr(case, "proposed_actions", None) or []:
        if getattr(action, "fix_kind", None) is not None and pruned.intersection(
            getattr(action, "target_ids", None) or ()
        ):
            action.target_ids = [t for t in action.target_ids if t not in pruned]
        if pruned.intersection(getattr(action, "licence_ids", None) or ()):
            action.licence_ids = [t for t in action.licence_ids if t not in pruned]
    case.causal_edges[:] = [
        e
        for e in case.causal_edges
        if e.cause_node_id in case.causal_nodes
        and e.effect_node_id in case.causal_nodes
    ]


def attach_root(
    case: Case, hyp: "Hypothesis", root_id: str, path: list, turn: int
) -> None:
    """Point ``hyp`` at ``root_id`` along ``path``, the attach dated ``turn``
    (the emission's): the one writer of the attach stamps and of a deepening's
    record, for an emitted re-root and an orphan adoption alike (#2036 D2.3).

    The stored ``root_first_attached_turn`` never moves once written; a node
    attached before it was recorded keeps its last attach as the first
    (#2501). Re-rooting past the old root (the new path runs through it)
    says a cause sits above that node: a verdict recorded before is cleared
    (the stored ``False`` cites nothing, so it reads ``None``), save a cited
    ``False``, whose row still shows the mechanism (#3382); the rung is
    positional while the chain stands and no standing hypothesis heads the
    node (``deepened_past_root_ids``), and ``deepened_to`` names the root it
    was deepened to, so a relapse observed on it still fails window 0. The new root lists the
    old in ``deepened_from``, appended and never removed: a root one
    hypothesis deepened past can become another's and be deepened again,
    which overwrites ``deepened_to`` (#3425). A move to another
    chain says nothing about the old root."""
    old_root = hyp.root_node_id
    hyp.root_node_id = root_id
    hyp.path = path
    if old_root == root_id:
        return
    attached = case.causal_nodes[root_id].metadata
    attached.setdefault(
        "root_first_attached_turn", attached.get("root_attached_turn", turn)
    )
    attached["root_attached_turn"] = turn
    stale = case.causal_nodes.get(old_root) if old_root else None
    if stale is not None and stale.node_type == NodeType.ROOT and old_root in path:
        if not stale.re_produced:
            stale.record_root_terminal(False, None, turn)
        stale.metadata["deepened_to"] = root_id
        lineage = attached.setdefault("deepened_from", [])
        if old_root not in lineage:
            lineage.append(old_root)


def _hypothesis_lacks_real_chain(hyp: "Hypothesis") -> bool:
    """True when the hypothesis is flat or carries only a degenerate stub (a
    2-node root->D path). Re-attaching only such a hypothesis avoids clobbering
    one that already owns a real multi-rung chain — that case is a genuine
    separate representation, left for an LLM nudge instead."""
    return not hyp.path or len(hyp.path) <= 2


def _carry_root_verdict(
    case: Case, old_root: "CausalNode | None", new_root: "CausalNode", path: list[str]
) -> None:
    """Record ``old_root``'s standing why-stopping verdict on ``new_root``, the
    root its hypothesis was moved to, with the rows and the turn it was given
    with (#3028). Not when ``path`` runs through ``old_root`` (a deepening,
    settled by ``attach_root``), when ``new_root`` has a standing verdict of its
    own, or when its rows refute ``old_root`` (it holds nothing, #2059). That is
    read from its links: ``node_state`` is derived later in the turn."""
    if (
        old_root is None
        or old_root.root_terminal is None
        or old_root.node_id in path
        or new_root.root_terminal is not None
        or refuted_by_its_rows(old_root, evidence_category_map(case))
    ):
        return
    new_root.record_root_terminal(
        old_root.root_terminal,
        old_root.metadata["root_terminal_evidence_ids"],
        old_root.metadata.get("root_terminal_turn"),
    )


def resolve_orphan_chains(case: Case, *, turn: int | None = None) -> list[dict]:
    """Resolve emitted chains the LLM left unlinked (the invariant: every chain
    explaining D attaches to exactly one hypothesis). Run AFTER chain ingest.

    For each ORPHAN root (a ROOT node on no hypothesis path, anchoring a chain
    that reaches D), score its statement against every hypothesis:

    - **T1 — deterministic re-attach.** Exactly one hypothesis restates it
      ``>= RESTATEMENT_STRONG`` with no other ``>= RESTATEMENT_AMBIGUOUS``, and
      that hypothesis lacks a real chain of its own: re-root it onto the orphan
      chain, carry its old root's standing verdict there
      (``_carry_root_verdict``) and GC its abandoned stub. Mutates the graph in
      place.
    - **T2a — ambiguous.** The orphan restates a hypothesis but not
      unambiguously (best in ``[AMBIGUOUS, STRONG)``, or two-plus hypotheses
      ``>= AMBIGUOUS``, or the sole strong match already owns a real chain):
      returned for the caller to surface as a one-turn LLM nudge. NOT
      auto-resolved.
    - **benign.** Matches no hypothesis (best ``< AMBIGUOUS``): left as a
      standalone candidate root ("an unexplained candidate root is fine").

    Returns the ambiguous orphans (each ``{root_id, statement,
    candidate_hypotheses}``) for T2a; T1 re-attachments are applied in place,
    their attach dated ``turn``: the emission's, the current turn by default.
    """
    turn = case.current_turn if turn is None else turn
    if not any(n.node_type == NodeType.PROBLEM for n in case.causal_nodes.values()):
        return []

    # ``referenced`` is the set of load-bearing nodes; it only changes when a T1
    # re-attach below mutates a hypothesis path, so compute it once and refresh
    # it only after an actual re-attach (not every iteration). Snapshot the
    # orphan-root candidates up front; a prior re-attach may GC or adopt a later
    # candidate, so re-check existence/membership per root.
    referenced = _referenced_node_ids(case)
    orphan_root_ids = [
        nid
        for nid, n in case.causal_nodes.items()
        if n.node_type == NodeType.ROOT and nid not in referenced
    ]

    # Hypotheses already re-rooted in THIS pass — excluded from later scoring so
    # one orphan cannot re-attach a hypothesis a previous orphan already took
    # (no churn), and an already-taken hypothesis cannot inflate another orphan's
    # ambiguity count and wrongly downgrade its clean match to a nudge.
    adopted: set[str] = set()
    ambiguous: list[dict] = []
    for root_id in orphan_root_ids:
        node = case.causal_nodes.get(root_id)
        if node is None or root_id in referenced:
            continue  # GC'd or adopted onto a path by a prior re-attach
        path = chain_path_to_problem(root_id, case)
        if not path:
            continue  # open chain not yet anchored to D — leave it

        scored = [
            (s, h)
            for h in case.hypotheses.values()
            if h.hypothesis_id not in adopted
            and (s := restatement_score(node.statement, h.statement))
            >= RESTATEMENT_AMBIGUOUS
        ]
        if not scored:
            continue  # benign standalone candidate root

        # T1: exactly one hypothesis matches (so the sole match is also the only
        # one >= STRONG, since STRONG > AMBIGUOUS), it owns no real chain, and the
        # overlap is substantive (not a single-word containment artifact).
        if (
            len(scored) == 1
            and scored[0][0] >= RESTATEMENT_STRONG
            and _hypothesis_lacks_real_chain(scored[0][1])
            and _substantive_overlap(node.statement, scored[0][1].statement)
        ):
            hyp = scored[0][1]
            old_path = hyp.path or []
            # The cause this hypothesis names is posited from now (#2036); an
            # adoption through its old root deepens it (#2036 D2.3).
            old_root = case.causal_nodes.get(hyp.root_node_id or "")
            attach_root(case, hyp, root_id, path, turn)
            _carry_root_verdict(case, old_root, node, path)
            prune_abandoned_nodes(case, old_path)
            adopted.add(hyp.hypothesis_id)
            referenced = _referenced_node_ids(case)  # graph changed — refresh
            continue

        # T2a: matched but ambiguous (or the strong match already owns a chain).
        ambiguous.append(
            {
                "root_id": root_id,
                "statement": node.statement,
                "candidate_hypotheses": [
                    h.statement
                    for _, h in sorted(scored, key=lambda sh: sh[0], reverse=True)
                ],
            }
        )
    return ambiguous
