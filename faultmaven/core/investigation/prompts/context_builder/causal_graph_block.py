import logging
from dataclasses import dataclass
from itertools import product
from typing import Callable, Optional

from faultmaven.core.investigation.causal_graph.projection import standing_hypotheses
from faultmaven.core.investigation.causal_graph.support import (
    BLOCK_REASON_COUNT,
    BLOCK_REASON_HEDGED,
    BLOCK_REASON_MIRROR,
    BLOCK_REASON_RESTATEMENT,
    restatement_held_root_ids,
    root_support_block_reasons,
)
from faultmaven.core.investigation.cause_assurance import (
    FIX_SUCCEEDED,
    deepened_past_root_ids,
    latest_decided_fix_window,
    terminal_floor,
)
from faultmaven.core.investigation.narration.notices import HOLD_ASK_ONCE_EXIT
from faultmaven.core.investigation.narration.prompt_state import cause_work_rule
from faultmaven.modules.case.contracts import (
    Case,
    CaseOutcome,
    CaseState,
    NodeState,
    NodeType,
)

from .narration_fold import NarrationFold

logger = logging.getLogger(__name__)


def _one_line(s: str, width: int = 140) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= width else s[: width - 3] + "..."


#: The causal graph's own budget inside the reserve (#3395). The block is
#: reserved because it is the turn's id surface: the schema lets the model
#: write against its ``cn_...`` and ``[hyp_...]`` ids, so a turn that cannot
#: see them restates causes as duplicate nodes. Over the cap it degrades by
#: whole lines in tiers, ids last (``render_causal_graph``).
CAUSAL_GRAPH_MAX_TOKENS = 1000

#: Statement width in the terse tier, and none in the ids-only tier.
_TERSE_WIDTH = 60


#: How many refuted hypotheses the one-line record names. The reminder sits in
#: the never-trimmed reserve, so its length must not grow with the case.
MAX_NAMED_EXCLUSIONS = 5


def named_exclusions(case: Case) -> tuple[list, int]:
    """The refuted hypotheses the record names (the latest refuted first, at
    most ``MAX_NAMED_EXCLUSIONS``) and how many more are refuted. The fallback
    prompt lists the same ones, so no id it names is shown without its
    statement."""
    refuted = sorted(
        (h for h in case.hypotheses.values() if h.state.value == "refuted"),
        key=lambda h: h.last_updated_turn or 0,
        reverse=True,
    )
    return refuted[:MAX_NAMED_EXCLUSIONS], max(0, len(refuted) - MAX_NAMED_EXCLUSIONS)


def fix_confirmed(case: Case) -> bool:
    """The latest decided fix window SUCCEEDED: the cause and the problem both
    observed gone after the fix. Reads every evidence row; compute it once per
    prompt build and pass it in."""
    window = latest_decided_fix_window(case)
    return window is not None and window.state == FIX_SUCCEEDED


def exclusion_record(
    case: Case,
    *,
    list_refuted: bool,
    confirmed: bool | None = None,
    counterfactual: bool = True,
) -> str:
    """What the record excludes, stated plainly (#1911): the engine renders
    the fact, and the model judges what to say about the alternatives.

    Every REFUTED hypothesis stands on data (the refutation rule), so "ruled
    out" is exactly the refuted set. A confirmed fix is the counterfactual,
    which shows a competitor was not what caused this problem without showing
    it absent; ``counterfactual=False`` leaves that sentence to a caller that
    states it as its rule.

    ``list_refuted`` renders each refuted hypothesis with its reason, for the
    condensed stage blocks that otherwise show only the standing causes; the
    full graph block already lists them. ``confirmed`` is ``fix_confirmed``,
    computed by the caller when it already has it. Empty when the case has no
    hypothesis to speak of."""
    shown = [h for h in case.hypotheses.values() if h.state.value != "retired"]
    if not shown:
        return ""
    lines = []
    if list_refuted:
        lines.extend(
            f"- [{h.hypothesis_id}] {_one_line(h.statement)} (REFUTED) — "
            f"Refuted because: {_one_line(h.refutation_reason)}"
            for h in shown
            if h.state.value == "refuted"
        )
    named, more = named_exclusions(case)
    if named:
        ids = ", ".join(h.hypothesis_id for h in named)
        if more:
            ids += f" and {more} more"
        summary = (
            f"Ruled out on record: {ids} (each refuted by evidence). No other "
            f"alternative is excluded on record."
        )
    else:
        summary = (
            "Ruled out on record: nothing. No alternative cause is excluded by "
            "evidence on record."
        )
    if counterfactual and (fix_confirmed(case) if confirmed is None else confirmed):
        summary += (
            " The latest fix is confirmed (the cause and the problem observed "
            "gone after it): an unexcluded alternative was not what caused this "
            "problem, but is not shown absent."
        )
    lines.append(summary)
    return "\n".join(lines)


_EXCLUSION_RULE = "exclusion rule"


def exclusions_reminder_parts(
    case: Case, fold: NarrationFold | None = None
) -> tuple[str, str] | None:
    """The record and the rule to restate beside the user's message (#1911),
    or None.

    The full record sits in the causal graph block, and the rule in the
    investigation base, both far from the question. A live run (login-401,
    2026-10-11) had both in its prompt and still answered "what rules out the
    alternatives?" with exclusions nothing on record backed. So the fact is
    repeated in the slot read last, with the one rule; the model judges what to
    say. Only while INVESTIGATING and once a hypothesis exists to speak of.

    The rule has two halves. "Say ruled out only of what is on record" always
    applies. The action half depends on the case: after a confirmed fix it is
    the counterfactual (an unexcluded alternative was not what caused this
    problem; asking for checks would pull against the resolve turn); while the
    problem does not take cause work (a false-alarm hold, an unverified
    problem) it is left out, because a refutation would be refused; otherwise
    it is: name the check, or record the exclusion.

    Whether the problem takes cause work is the record's (``problem.status``,
    #2811 S2b-1c-i), read from ``fold`` (the prompt assembly's; a fresh one
    without it) only where that half is decided: past a confirmed fix and a
    record with nothing to speak of, it is not read. If it cannot be read,
    the action half is left out, as on an unverified problem, and the failure
    is logged and counted once per assembly (``NarrationFold``). Whether the
    fix is confirmed is read fresh from the same fold (``fix_confirmed``,
    ruling Q1 (a)); the record of exclusions is case content, read from
    ``case.hypotheses``."""
    if case.state != CaseState.INVESTIGATING:
        return None
    fold = NarrationFold(case) if fold is None else fold
    confirmed = fold.fix_confirmed()
    record = exclusion_record(
        case, list_refuted=False, confirmed=confirmed, counterfactual=False
    )
    if not record:
        return None
    rule = 'Say "ruled out" only of a cause refuted on record.'
    if confirmed:
        rule += (
            " Of any other alternative, say it was not what caused this "
            "problem, never that it is absent."
        )
    elif _takes_cause_work(fold):
        rule += (
            " Any other alternative is not excluded: name the check that would "
            "settle it, or record the exclusion this turn (link the row that "
            "excludes it with stance REFUTES and set state=REFUTED)."
        )
    return record, rule


def _takes_cause_work(fold: NarrationFold) -> bool:
    outcome = fold.outcome(_EXCLUSION_RULE)
    return outcome is not None and cause_work_rule(outcome)


def exclusions_reminder(case: Case, fold: NarrationFold | None = None) -> str:
    """The reminder as the main prompt renders it: an engine-authored tag in
    the per-turn tail, its own reserved section (``{exclusions}``)."""
    parts = exclusions_reminder_parts(case, fold)
    if parts is None:
        return ""
    record, rule = parts
    return f"<exclusions_on_record>\n{record}\n{rule}\n</exclusions_on_record>\n\n"


# §7.1.2 MECE arbitration: contested roots (several simultaneously-
# validated, mutually-exclusive causes) get the discrimination ask
# rendered inline — without it the model sees several [root/validated]
# lines, reads the cause as settled, and never runs the test that
# separates them. Rendered through the SAME per-node reason → note maps
# as the §7.1 recovery notes; ``_root_recovery_reasons`` declares the
# order (a contested VALIDATED root leads with the discrimination ask, even
# if a future block reason ever annotates validated roots too).
_MECE_CONTESTED = "mece_contested"
# M1's terminal clause (#2036): a validated root whose hypothesis has not
# marked it terminal holds identification. The S3 question for that node,
# rendered on it, is the hold's recovery.
_WHY_OPEN = "why_open"
# D6 (#2036): a ``true`` verdict refused for want of a cited row, on the
# current root of a STANDING (ACTIVE or VALIDATED) hypothesis that the open-WHY
# hold does not cover (not yet validated). Render only: the hold population is
# unchanged.
_VERDICT_REFUSED = "verdict_refused"

# Every hold's recovery note, by reason: the §7.1 grounding reasons, the §7.1
# restatement hold, the §7.1.2 MECE contest, M1's open WHY and a refused
# verdict. ``_root_recovery_reasons`` decides which a root carries.
_RECOVERY_NOTES: dict[str, str] = {
    # §7.1/INV-29 elicitation: a ROOT held from VALIDATED only by the
    # causal-grounding bar gets its REASON-SPECIFIC recovery action rendered
    # inline — without it the model sees a bare [root/inconclusive],
    # re-records the same datum (which the independence mirror collapses) or
    # re-hedges the same link, and stalls.
    BLOCK_REASON_COUNT: (
        " — needs a SECOND INDEPENDENT causal observation to validate "
        "(re-recording the same datum does not count)"
    ),
    BLOCK_REASON_MIRROR: (
        " — needs a SECOND INDEPENDENT causal observation to validate "
        "(re-recording the same datum does not count)"
    ),
    BLOCK_REASON_HEDGED: (
        " — its causal support is self-hedged (stance_confidence below "
        "0.6); record a CONFIDENT causal observation to ground it"
    ),
    # §7.1 restatement guard. Its own arm because its recovery is the
    # OPPOSITE of the grounding arms': this root's evidence bar is already
    # met, so more SUPPORTING observations move nothing. Without the note
    # the model sees a bare [root/inconclusive] beside confident causal
    # supports and keeps collecting (fm#1137: nine turns of it).
    #
    # BOTH recoveries are named because the held population is not one
    # shape. A root held by the problem ANCHORS alone is the symptom
    # restated and needs a new MECHANISM statement; a root held by frame
    # DILUTION — several different causes' hypotheses that between them
    # cover this one, the documented <=2% FP class — validates the moment
    # one of those alternatives is refuted or retired. (The third shape, a
    # standing DUPLICATE of the root's own hypothesis, was the fm#1137
    # known limit and is no longer held at all: fm#1122's §7.1 attribution
    # test releases a root whose whole overlap ONE standing explanation
    # accounts for.) The engine cannot tell the remaining two apart (that is
    # the fm#1137 known limit), so telling the model only the surgery half
    # would be categorically false for the dilution slice and would repeat,
    # in a new place, the wrong-recovery-advice failure this note exists to
    # fix.
    #
    # Spelled as ADD-and-relink, not "restate this node", because
    # state_updates carries no node-update field — causal_nodes_to_add /
    # causal_edges_to_add / node_evidence_links only, and
    # ingest_emitted_chain reuses a node solely on an exact normalised
    # statement match. A model told to "restate" either no-ops (the hold
    # persists) or mints a root carrying none of the held node's evidence
    # links, landing at CANDIDATE with zero supports. The produces edge is
    # named explicitly because ``_attach`` DECLINES a re-root whose new
    # chain does not reach D — omit it and the re-root is refused (with a
    # feedback line, #3029), the hold persists, and the relinked evidence
    # strands on a validated, hypothesis-less orphan root.
    BLOCK_REASON_RESTATEMENT: (
        " — fully supported, but its statement adds no content beyond what "
        "the problem and the other hypotheses already say, so MORE "
        "SUPPORTING EVIDENCE WILL NOT VALIDATE IT. Two recoveries: if an "
        "overlapping ALTERNATIVE hypothesis is what this restates, REFUTE "
        "or RETIRE that alternative; if this node is the symptom restated, "
        "add a NEW root naming the specific MECHANISM (what is "
        "misconfigured/exhausted/failing), give it a produces edge so its "
        "chain reaches D, point this hypothesis's root_node_ref at it, and "
        "re-link this node's ev_ ids to it via node_evidence_links"
    ),
    _MECE_CONTESTED: (
        " — one of several simultaneously-validated MUTUALLY-EXCLUSIVE roots: "
        "cause identification is HELD until discriminating evidence refutes "
        "the alternatives (at most one can be the real cause)"
    ),
    _WHY_OPEN: (
        " — its WHY is open (ROOT-CAUSE TEST, clause b): no row yet shows how "
        "the state came to be, or a row shows a mechanism producing it again. "
        "Ask once for a record of how it was issued or set, by what act or "
        "change. Mark this root terminal on its hypotheses_to_update entry once a "
        "causal_evidence row recorded since this root, or a root it deepens, "
        "was posited shows how the "
        "state came to be and none shows a mechanism: root_is_terminal true, "
        "citing that row in terminal_basis_evidence_ids. Or re-root this "
        "hypothesis onto the mechanism a row shows. The cause is not identified "
        "until one of them is done"
    ),
    _VERDICT_REFUSED: (
        " — its root_is_terminal true was refused: it cited no causal_evidence "
        "row recorded since this root, or a root it deepens, was posited. Cite in "
        "terminal_basis_evidence_ids the row that shows how the state came to be"
    ),
}


def refused_verdict_root_ids(case: Case) -> set[str]:
    """The STANDING hypotheses' current roots whose last ``true`` verdict was
    refused for want of a cited row (``root_terminal_refused_turn``) and that
    stand without a ``True``. A hypothesis no longer standing takes no update,
    so its root is never asked."""
    nodes = case.causal_nodes or {}
    return {
        h.root_node_id
        for h in standing_hypotheses(case)
        if (node := nodes.get(h.root_node_id or "")) is not None
        and node.node_type == NodeType.ROOT
        and "root_terminal_refused_turn" in node.metadata
        and node.root_terminal is not True
        and node.node_state != NodeState.REFUTED
    }


#: The graph block's one line, in place of the MECE-contested, why-open and
#: verdict-refused notes, when the record could not be read this turn
#: (#2811 S2b-2a).
RECOVERY_OMITTED = (
    "Root recovery notes (MECE-contested, why-open, verdict-refused) could not "
    "be read this turn; do not treat a validated root as the identified cause "
    "this turn."
)
_RECOVERY_BLOCK = "graph block's recovery section"
#: The last resort's line: the notes were read, and left out for space (#3396).
_NOTES_OMITTED = "Recovery notes omitted for space"

# The populations ``_root_recovery_reasons`` reads: the first two by the
# record field that holds them (#2811 S2b-2a), the others by the live
# predicate that produces them.
_MECE_POPULATION = "record:cause.contested_root_ids"
_WHY_POPULATION = "record:cause.held_open_root_ids"
_REFUSED_POPULATION = "refused_verdict_root_ids"
_RESTATEMENT_POPULATION = "restatement_held_root_ids"
_GROUNDING_POPULATION = "root_support_block_reasons"

# The population pairs that are disjoint by their predicates' definitions.
# The grounding and restatement holds exclude VALIDATED roots, and the MECE
# contest holds only VALIDATED ones. The grounding bar's population excludes
# restating roots, and the restatement hold requires that bar met. A root
# found in one of these pairs means a predicate has drifted from its
# definition or, for a pair with the MECE contest (read off the record, the
# others live), that the record and a live predicate disagree, so
# ``_root_recovery_reasons`` logs it at ERROR.
_DISJOINT_POPULATIONS = (
    frozenset({_GROUNDING_POPULATION, _RESTATEMENT_POPULATION}),
    frozenset({_GROUNDING_POPULATION, _MECE_POPULATION}),
    frozenset({_RESTATEMENT_POPULATION, _MECE_POPULATION}),
)


def _root_recovery_reasons(
    case: Case, outcome: Optional[CaseOutcome]
) -> dict[str, list[str]]:
    """The recovery notes each root carries, by root node id, in render order.

    Rendering only: it feeds the per-root note in
    ``_build_causal_graph_block`` and nothing else, and no decision path (a
    gate, a transition, a disposition, a metric) may read it: it adds a
    render-only note (``verdict_refused``) to the holds, and #1141's review
    asked that this classification never be exported where it could start
    influencing state.

    A root under more than one hold carries the note of each, concatenated in
    one declared order, so every note says what still blocks it:

    1. ``mece_contested``: several validated, mutually-exclusive roots hold
       identification whatever any root's terminal verdict, so discriminating
       between them is the move that advances the case.
    2. ``why_open``, which holds two slices of roots.
       - A validated root without a ``True`` verdict: identification needs its
         WHY answered too, so on a contested root this note follows the
         contest's. The grounding and restatement holds exclude validated
         roots.
       - A root its hypothesis marked non-terminal: the model has said
         something produces it, so a re-root is what identification needs. On
         a root that is not validated the grounding or restatement hold still
         blocks it too, so that note follows (#2059).
    3. ``verdict_refused``: a root outside the WHY hold whose ``true`` was
       refused for want of a cited row (D6); the note says what the verdict
       needs. Render only: no hold reads it.
    4. ``restates_frame``, then the grounding reasons (``count``,
       ``mirror_collapse``, ``hedged_only``). These two never meet.

    Pairs that can co-occur, rendering both notes: why_open with
    mece_contested, with a grounding reason and with restates_frame, and
    verdict_refused with a grounding reason and with restates_frame.
    verdict_refused excludes why_open by construction. The grounding,
    restatement and contest populations are pairwise disjoint by their
    predicates' definitions (``_DISJOINT_POPULATIONS``). A root found in one
    of them is logged at ERROR as ``recovery_note_population_collision``,
    once per root, naming every population it is in: a predicate drifted
    from its definition, or the record's contest and a live predicate
    disagree. Its notes are still the ones this order renders, and building
    the prompt never raises.

    The contested and held-open roots are the record's
    (``cause.contested_root_ids``, ``cause.held_open_root_ids``, #2811
    S2b-2a). With no record (``outcome`` None) the first three notes are not
    rendered, since the refused population excludes the held-open one.
    """
    populations: tuple = ()
    if outcome is not None:
        why = set(outcome.cause.held_open_root_ids)
        populations = (
            (
                _MECE_POPULATION,
                dict.fromkeys(outcome.cause.contested_root_ids, _MECE_CONTESTED),
            ),
            (_WHY_POPULATION, dict.fromkeys(why, _WHY_OPEN)),
            (
                _REFUSED_POPULATION,
                dict.fromkeys(refused_verdict_root_ids(case) - why, _VERDICT_REFUSED),
            ),
        )
    populations += (  # in render order
        (
            _RESTATEMENT_POPULATION,
            dict.fromkeys(restatement_held_root_ids(case), BLOCK_REASON_RESTATEMENT),
        ),
        (_GROUNDING_POPULATION, root_support_block_reasons(case)),
    )
    reasons: dict[str, list[str]] = {}
    found_in: dict[str, list[str]] = {}
    for name, population in populations:
        for root_id, reason in population.items():
            reasons.setdefault(root_id, []).append(reason)
            found_in.setdefault(root_id, []).append(name)
    for root_id, names in found_in.items():
        if any(pair <= set(names) for pair in _DISJOINT_POPULATIONS):
            logger.error(
                "recovery_note_population_collision: root %s is in %s, which "
                "include a pair declared disjoint (a predicate drifted, or the "
                "record and a live predicate disagree); rendering its %r notes",
                root_id,
                names,
                reasons[root_id],
                extra={
                    "event": "recovery_note_population_collision",
                    "root_id": root_id,
                    "populations": names,
                },
            )
    return reasons


@dataclass(frozen=True)
class _GraphFacts:
    """What every tier of the block renders from, read once per render
    (#3396 review): the record, each root's recovery reasons, whether the
    record holds identification open, and the roots a chain was deepened
    past."""

    active_h: list
    outcome: Optional[CaseOutcome]
    reasons: dict[str, list[str]]
    held: bool
    below_the_root: set[str]
    exclusions: str


def _graph_facts(case: Case, fold: Optional[NarrationFold]) -> Optional[_GraphFacts]:
    """The block's facts, or None when there is nothing to render: no active
    hypothesis and no causal node but the problem."""
    nodes = case.causal_nodes or {}
    active_h = [h for h in case.hypotheses.values() if h.state.value != "retired"]
    if not active_h and all(n.node_type.value == "problem" for n in nodes.values()):
        return None
    outcome = (NarrationFold(case) if fold is None else fold).outcome(_RECOVERY_BLOCK)
    return _GraphFacts(
        active_h=active_h,
        outcome=outcome,
        reasons=_root_recovery_reasons(case, outcome),
        # The hold's ask-once exit, after a held root's notes, only while the
        # record holds identification open: a why-open root beside an
        # identified cause is not one whose cause is "not established" (#3382).
        held=outcome is not None and outcome.cause.identification_held_open,
        # A root a chain was deepened past keeps its stored type (the
        # cluster-origin machinery and a later re-root back onto it read it),
        # but it has a cause above it now, so it is a rung (#2036). The label,
        # the bar, the notes and the grade read one predicate over the
        # STANDING hypotheses (#2060): a node one of them is headed by (its
        # root, else its path's first node) stays a root on every path
        # through it, and the ROOT-typed nodes on a refuted or inconclusive
        # chain show as roots.
        below_the_root=deepened_past_root_ids(case),
        exclusions=exclusion_record(case, list_refuted=False),
    )


def _build_causal_graph_block(case: Case, fold: Optional[NarrationFold] = None) -> str:
    """Render the causal graph (hypotheses ARE chains, methodology M3).

    Render the chain STRUCTURE with node ids — not flat statements — so the LLM
    EXTENDS the existing graph: it references an existing node's ``cn_...`` id
    (in produces / root_node_ref / node_evidence_links) instead of re-stating a
    cause as a fresh duplicate node. That cross-turn re-emission is what
    fragments grounding across duplicate roots and stalls cause_state at UNKNOWN
    (the node-identity loop was previously open: the engine assigned ids but
    never rendered them back, so the LLM could not reference them). REFUTED
    hypotheses keep their refutation_reason inline (anti-amnesia, Rule 8:
    prevents re-proposing a rejected theory); the pair-integrity invariant
    guarantees it is non-empty when state=REFUTED.

    Returns an empty string when the case has no active hypotheses and no
    causal node but the problem (nothing to render yet).

    The contested and held-open roots are read off the record, from ``fold``
    (the prompt assembly's; a fresh one without it). If it cannot be read,
    the block renders ``RECOVERY_OMITTED`` once in place of those notes and
    the refused-verdict ones; the failure is logged and counted once per
    assembly (``NarrationFold``).

    This is the full tier; ``render_causal_graph`` holds it to its cap.
    """
    facts = _graph_facts(case, fold)
    return "\n".join(_graph_lines(case, facts)) if facts else ""


def _graph_lines(
    case: Case,
    facts: _GraphFacts,
    *,
    width: int = 140,
    grouped: bool = False,
    omit_notes: bool = False,
) -> list[str]:
    """The block's lines. ``width`` bounds each statement (0 shows none).
    ``grouped`` states each reason's note once, after the chains, with the
    ids of every node carrying it, and tags each noted node line with its
    reasons; ``omit_notes`` (the last resort) puts one line naming the
    omitted tags in place of that notes block."""
    nodes = case.causal_nodes or {}

    def _text(statement: str) -> str:
        return f" {_one_line(statement, width)}" if width else ""

    # Each reason's note, keyed by its text (count and mirror share one): tag, ids.
    groups: dict[str, tuple[str, list[str]]] = {}

    def _note(r: str) -> str:
        # Closed with a full stop: a note after it is not read as its clause.
        exit_ = ". " + HOLD_ASK_ONCE_EXIT + "." if facts.held and r == _WHY_OPEN else ""
        return _RECOVERY_NOTES.get(r, "") + exit_

    def _node_line(indent: str, n, node_type: str | None = None) -> str:
        reasons = facts.reasons.get(n.node_id, ())
        note = "".join(map(_note, reasons))
        if note and grouped:
            tags: dict[str, None] = {}  # every line its tags; each id listed once
            for text, r in ((_note(r), r) for r in reasons if _note(r)):
                tag, ids = groups.setdefault(text, (r, []))
                if n.node_id not in ids:
                    ids.append(n.node_id)
                tags[tag] = None
            note = f" [notes: {'+'.join(tags)}]"
        shown = node_type or n.node_type.value
        # A node validated as a rung, shown as a root before the derive judges
        # it as one, is not a validated root (#2060).
        state = (
            NodeState.INCONCLUSIVE
            if shown == "root" and n.validated_as_rung
            else n.node_state
        )
        # D6's floor: a verdict cites rows recorded since a hypothesis first
        # attached to the root, or to a root it deepens (#3425). A root never
        # attached has no floor yet.
        attached = {"root_first_attached_turn", "root_attached_turn"} & set(n.metadata)
        posited = ""
        if shown == "root" and attached:
            first, floor = n.root_first_attached_turn, terminal_floor(case, n)
            deepens = (
                f", deepening a root posited turn {floor}" if floor < first else ""
            )
            posited = f" (posited turn {first}{deepens})"
        return (
            f"{indent}{n.node_id} [{shown}/"
            f"{state.value}]{_text(n.statement)}{posited}{note}"
        )

    on_path: set[str] = set()
    lines = [
        "<causal_graph>",
        "Chains built so far (D = the problem). REFERENCE these cn_... ids when "
        "extending — attach evidence or new rungs to an existing node rather "
        "than re-stating a cause already present as a new node. Reference a "
        "hypothesis by its [hyp_...] id in hypothesis_evidence_links and "
        "hypotheses_to_update.",
    ]
    if facts.outcome is None:
        lines.append(RECOVERY_OMITTED)
    for h in facts.active_h:
        lines.append(
            f"- [{h.hypothesis_id}]{_text(h.statement)} "
            f"(Confidence: {h.likelihood * 100:.0f}%, State: {h.state.value})"
        )
        chain_ids = h.path or ([h.root_node_id] if h.root_node_id else [])
        if not chain_ids and h.state.value not in ("refuted", "retired"):
            # An unanchored hypothesis renders as a bare statement with no rungs
            # under it — legible only if you notice an absence. Say it, the same
            # way the block names every other recovery action inline. This is the
            # recovery path after the engine REFUSES a root_node_ref that named a
            # root another hypothesis already owns (fm#1091): without the ask
            # restated here, the model has no reason to revisit an anchoring it
            # believes it already made.
            lines.append(
                "    (no chain yet — emit this hypothesis's OWN root cause node "
                "and point root_node_ref at it; a root another hypothesis "
                "already owns cannot be reused)"
            )
        for nid in chain_ids:
            n = nodes.get(nid)
            if n is None or n.node_type.value == "problem":
                continue
            on_path.add(nid)
            lines.append(
                _node_line(
                    "    ", n, "intermediate" if nid in facts.below_the_root else None
                )
            )
        if h.state.value == "refuted" and h.refutation_reason and width:
            lines.append(
                f"    Refuted because: {_one_line(h.refutation_reason, width)}"
            )
    if facts.exclusions:
        lines.append(f"  {facts.exclusions}")
    # Standalone nodes on no hypothesis path — surface their ids so the LLM
    # attaches/extends them instead of re-emitting the same cause.
    orphans = [
        n
        for nid, n in nodes.items()
        if nid not in on_path and n.node_type.value != "problem"
    ]
    if orphans:
        lines.append(
            "  Unattached causes already in the graph — reference these ids, "
            "do not re-emit:"
        )
        for n in orphans:
            lines.append(_node_line("    ", n))
    if groups and omit_notes:
        tags = ", ".join(tag for tag, _ids in groups.values())
        lines.append(
            f"  {_NOTES_OMITTED} ({tags}); do not treat a validated root as the "
            "identified cause this turn."
        )
    elif groups:
        lines.append("  Recovery notes, each for the ids it lists:")
        lines.extend(
            f"    [notes: {tag}] {', '.join(ids)}{note}"
            for note, (tag, ids) in groups.items()
        )
    lines.append("</causal_graph>")
    return lines


def render_causal_graph(
    case: Case,
    fold: Optional[NarrationFold],
    count: Callable[[str], int],
    cap: int = CAUSAL_GRAPH_MAX_TOKENS,
) -> str:
    """The causal graph within ``cap`` tokens (#3395). A note is never
    dropped while the ids and the notes stated once fit (#3396 review).

    The full tier (notes inline on their node lines) while it fits. Over the
    cap, each distinct note is stated once after the chains, with its ids,
    at full width, then with statements cut to ``_TERSE_WIDTH``, then with
    none, each width inline before grouped. Then chain lines are cut from the
    tail, notes kept (``fit_lines``); last, one line naming the notes' tags
    stands in for a notes block that alone does not fit."""
    facts = _graph_facts(case, fold)
    if facts is None:
        return ""
    block = ""
    for width, grouped in product((140, _TERSE_WIDTH, 0), (False, True)):
        block = "\n".join(_graph_lines(case, facts, width=width, grouped=grouped))
        if count(block) <= cap:
            return block
    lines = _graph_lines(case, facts, width=0, grouped=True)
    notes = len(lines) - next(
        (i for i, line in enumerate(lines) if line.startswith("  Recovery notes")),
        len(lines) - 1,
    )
    if count("\n".join(lines[:2] + lines[-notes:])) > cap:
        lines = _graph_lines(case, facts, width=0, grouped=True, omit_notes=True)
        notes = 2 if lines[-2].startswith(f"  {_NOTES_OMITTED}") else 1
    return fit_lines("\n".join(lines), count, cap, keep_tail=notes)


def fit_lines(
    block: str, count: Callable[[str], int], cap: int, keep_tail: int = 1
) -> str:
    """``block`` within ``cap`` tokens by whole lines: its first two (the
    opening tag and the line under it) and its last ``keep_tail`` (the
    closing tag, and any block before it that must stay) kept, the lines
    between dropped from their tail and counted on one."""
    if not block or count(block) <= cap:
        return block
    lines = block.split("\n")
    head, body, tail = lines[:2], lines[2:-keep_tail], lines[-keep_tail:]
    total = len(body)
    while body:
        body.pop()
        omitted = total - len(body)
        fitted = "\n".join(
            head + body + [f"  [... {omitted} line(s) omitted for space ...]"] + tail
        )
        if count(fitted) <= cap:
            return fitted
    return "\n".join(head + tail)
