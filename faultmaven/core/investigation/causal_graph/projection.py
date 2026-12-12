from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from faultmaven.core.investigation.cause_assurance import STANDING_HYP_STATES
from faultmaven.modules.case.contracts import HypothesisState, NodeState

from .queries import is_chain_root_identified, is_chain_root_validated

if TYPE_CHECKING:
    from faultmaven.modules.case.contracts import Case


def standing_hypotheses(case: Case):
    """Yield the case's standing-cause hypotheses (``STANDING_HYP_STATES``)."""
    return (h for h in case.hypotheses.values() if h and h.state in STANDING_HYP_STATES)


def any_chain_root_validated(case: Case) -> bool:
    """§9.2: does some STANDING hypothesis's chain ROOT node read VALIDATED? This
    is the chain-mode ``cause_state=IDENTIFIED`` signal."""
    return any(
        is_chain_root_validated(h, case.causal_nodes) for h in standing_hypotheses(case)
    )


def identified_root_ids(case: Case) -> set[str]:
    """The STANDING hypotheses' chain roots that stand as the identified root
    cause: validated AND marked terminal (M1, #2036)."""
    return {
        h.root_node_id
        for h in standing_hypotheses(case)
        if is_chain_root_identified(h, case.causal_nodes)
    }


def any_chain_root_identified(case: Case) -> bool:
    """Does some STANDING hypothesis's chain root stand as the identified root
    cause (``identified_root_ids``)? This is the chain-mode
    ``cause_state=IDENTIFIED`` signal."""
    return bool(identified_root_ids(case))


def held_open_root_ids(case: Case) -> set[str]:
    """The STANDING hypotheses' chain roots whose why is open (#2036): a
    validated root without a ``True`` verdict (the cause holds; whether
    something produces it is unanswered), or a root its hypothesis marked
    ``False`` (the model says something produces it) that the evidence has not
    refuted. An INCONCLUSIVE one stays: it is a cause still in play whose why
    is open. A refuted root is no standing cause, so it holds nothing (#2059).
    While one stands and no root is identified, identification is held."""
    nodes = case.causal_nodes
    return {
        h.root_node_id
        for h in standing_hypotheses(case)
        if h.root_node_id in nodes
        and nodes[h.root_node_id].node_state != NodeState.REFUTED
        and not is_chain_root_identified(h, nodes)
        and (
            is_chain_root_validated(h, nodes)
            or nodes[h.root_node_id].root_terminal is False
        )
    }


def origin_declared_root_ids(case: Case) -> set[str]:
    """The DECLARATION (#3382): the held-open validated roots (not validated
    as a rung) whose verdict is ``False`` with the origin declared unknown
    (``CausalNode.origin_unknown``). No verification, one-cause or pool gate:
    every text that would ask how such a root's state came to be reads this
    and does not ask again. It licenses nothing: the root is never
    identified, so its case can close with the change documented, never
    resolve on it."""
    nodes = case.causal_nodes
    return {
        node_id
        for node_id in held_open_root_ids(case)
        if nodes[node_id].node_state == NodeState.VALIDATED
        and not nodes[node_id].validated_as_rung
        and nodes[node_id].origin_unknown
    }


def identification_is_held_open(case: Case) -> bool:
    """Whether cause identification is held open (#2036): a held-open root
    stands (``held_open_root_ids``) and no root is identified
    (``identified_root_ids``). The one derivation (#3053 S3d-5): the cause
    recompute stores it (``cause_identification_held_open``), and the case
    outcome record's fold computes it for ``identification_held_open`` and
    the HELD_OPEN verdict."""
    return bool(held_open_root_ids(case)) and not identified_root_ids(case)


class HypothesisProjection(NamedTuple):
    """What :func:`project_hypothesis_states_from_roots` settled this call.

    ``changed`` keeps its original meaning — either direction moved.
    ``newly_validated`` carries the RISING edge alone: the ids the turn's
    ``hypotheses_validated`` progress arm is written from (#1284).

    ‼ This is a tuple, so it is **always truthy**, including
    ``HypothesisProjection(False, [])``. ``if project_hypothesis_states_from_roots
    (case):`` was a valid boolean read before #1284 and is now silently always
    True — read ``.changed`` explicitly. Both production callers unpack or
    discard, but one of them reaches this through the untyped ``_GRAPH_HOOKS``
    registry, where mypy sees ``Any`` and would not catch the bare form.
    """

    changed: bool
    newly_validated: list[str]


def project_hypothesis_states_from_roots(case: Case) -> HypothesisProjection:
    """#695 Defect A — derive each hypothesis's VALIDATED state from its chain
    ROOT node's ``node_state``. This is the SOLE producer of a VALIDATED
    hypothesis (the flat likelihood-threshold transition was removed). Returns
    ``(changed, newly_validated_ids)`` — True if any state changed, plus the ids
    that crossed INTO ``VALIDATED`` on this call.

    The id list is what the caller records as the turn's ``hypotheses_validated``
    progress arm (#1284). Because this is the sole producer, an arm written from
    anywhere else would be a second opinion about the same event; because the
    list carries only the RISING edge, a hypothesis that merely stays VALIDATED
    across turns cannot re-report itself as progress — the ``novel_*`` rule
    #1136 applied to the other artifact arms, here by construction. The revert
    direction (VALIDATED -> ACTIVE) moves ``changed`` but is deliberately absent
    from the list: losing validation is not advancement.

    Scope of that guarantee: it covers a STANDING value, not a FLAPPING one.
    VALIDATED is not sticky — the revert below fires whenever the chain root
    loses validation — so a hypothesis that loses and regains it IS re-reported.
    That is deliberate, and it is not the restatement leak #1136 closed: a
    restatement is the model re-emitting an artifact the case already holds,
    whereas re-validation means the case actually lost the root and re-earned it
    on new evidence. The same applies to ``cause_state`` under the §7.1.2 MECE
    hold. If oscillation is ever observed holding the stall net open live, the
    remedy is a once-per-case latch like INV-39's ``work_gate_crossed``.

    Invariant: a hypothesis reads ``VALIDATED`` ⟺ its chain root node is
    ``VALIDATED``. Because ``grade_cause_assurance`` returns ``NO_ROOT`` ⟺ no
    validated root node, this makes the report's "Validated" bucket, the cause
    grade, the runbook gate, and ``cause_state`` resolve to ONE determination —
    they can no longer disagree (the #695 divergence).

    Scope is VALIDATED only:
      * a STANDING (ACTIVE/VALIDATED) hypothesis whose root node is VALIDATED
        becomes VALIDATED;
      * a VALIDATED hypothesis whose root is no longer VALIDATED reverts to
        ACTIVE (a stale projection — e.g. the root lost validation to an
        evidence tie or the restatement guard on a pre-guard persisted case).
    ``REFUTED``/``RETIRED`` are NEVER touched: refutation is owned by the
    explicit lifecycle (``refute_hypothesis`` / M6 ``cause_refuted_by_evidence`` / an
    explicit user-or-LLM refute), which is already evidence-grounded and can
    legitimately refute a hypothesis whose root node is not itself REFUTED. A
    hypothesis with no ``root_node_id`` can never be VALIDATED — the graph is
    emission-only, so there is no flat validation floor.

    Ordering (load-bearing): run AFTER node-state settling — ``derive_node_states``
    INCLUDING the ``validate_by_exclusion`` re-derive — and AFTER the M6 demotion,
    so it reads final node states and cannot resurrect a just-REFUTED hypothesis
    to ACTIVE. Called at both settle points: the per-turn assessment recompute and
    the terminal confirm-stamp (a case reaching CONFIRMED via
    ``confirm_root_from_resolution_absence`` never recomputes, so its hypothesis
    must be re-projected there or the report would show it un-validated beside a
    CONFIRMED grade).
    """
    changed = False
    newly_validated: list[str] = []
    for hyp in case.hypotheses.values():
        # Only ACTIVE/VALIDATED are projection targets — INCONCLUSIVE, REFUTED
        # and RETIRED are owned by other lifecycle paths and must never be
        # overwritten here (the REFUTED no-clobber rule).
        if hyp.state not in STANDING_HYP_STATES:
            continue
        # A root validated as a rung is not validated until the derive judges
        # it as a root (#2060).
        root_validated = is_chain_root_validated(hyp, case.causal_nodes)
        if root_validated and hyp.state != HypothesisState.VALIDATED:
            hyp.state = HypothesisState.VALIDATED
            newly_validated.append(hyp.hypothesis_id)
            changed = True
        elif not root_validated and hyp.state == HypothesisState.VALIDATED:
            hyp.state = HypothesisState.ACTIVE
            # Re-entering the ACTIVE differential restarts the stagnation clock:
            # the age-based decay sweep skips non-ACTIVE hypotheses, so a
            # last_progress_at_turn left at the pre-validation touch would charge
            # the reverted candidate for the turns it spent VALIDATED and could
            # decay/retire it the instant it reverts, and a stagnation counter it
            # built up before validating would let anti-anchoring retire it on
            # the same turn. A just-devalidated theory gets the same fresh grace
            # as a newly-formed candidate: clock and counter both restart.
            hyp.last_progress_at_turn = case.current_turn
            hyp.last_updated_turn = case.current_turn
            hyp.iterations_without_progress = 0
            changed = True
    return HypothesisProjection(changed, newly_validated)
