"""Emitting an LLM-authored causal chain onto the case graph, and the garbage-collection and ambiguity-nudge passes that keep it consistent afterward."""

import logging
from typing import Any, Sequence

from faultmaven.core.investigation.causal_graph.ingestion import (
    chain_path_to_problem,
    ingest_emitted_chain,
    mirror_hypothesis_support_to_root_nodes,
)
from faultmaven.core.investigation.causal_graph.pruning import (
    attach_root,
    prune_abandoned_nodes,
    resolve_orphan_chains,
)
from faultmaven.core.investigation.cause_assurance import (
    ENGINE_EVIDENCE_AUTHOR,
    terminal_floor,
)
from faultmaven.core.investigation.lifecycle_metrics import (
    hypothesis_root_adoption_refused_total,
)
from faultmaven.core.investigation.narration.codes import NoticeCode
from faultmaven.core.investigation.problem_status import (
    cause_work_accepted,
    cause_work_staged,
)
from faultmaven.modules.case.contracts import (
    Case,
    EvidenceCategory,
    NodeType,
)

from .cause_work import refuse_cause_work
from .stage_gates import (
    _add_system_feedback,
    record_decision,
)
from .statement_revision import emission_turn
from .turn_records import _resolve_id_ref

logger = logging.getLogger(__name__)


def record_root_verdict(metadata: dict[str, Any], hyp_id: str, entry: Any) -> None:
    """Carry a hypothesis entry's why-stopping verdict (``root_is_terminal``)
    to chain emission, which records it on the hypothesis's root once that root
    is resolved: the root is commonly emitted, or re-rooted onto, in the same
    turn (#2036). The rows the verdict cites resolve here, through this turn's
    evidence slots, like every other cited id. The verdict carries its own
    entry's ``root_node_ref`` (None when it named none): the root it is about
    is the one that entry named, not one another entry of the same hypothesis
    named (#2536)."""
    verdict = getattr(entry, "root_is_terminal", None)
    if not isinstance(verdict, bool):
        return
    slots = metadata.get("evidence_slots", [])
    cited = [
        _resolve_id_ref(ref, slots, "ev_")
        for ref in getattr(entry, "terminal_basis_evidence_ids", None) or []
    ]
    ref = getattr(entry, "root_node_ref", None) or None
    metadata.setdefault("hyp_root_verdicts", {})[hyp_id] = (verdict, cited, ref)


def resolve_root_ref(case: Case, ref: str | None, created: Sequence[str]) -> str | None:
    """Resolve a root ref (a cn_ id, or ``new_index_N`` into ``created``, the
    emission's nodes) to a ROOT node id, or None.

    A hypothesis root must be a ROOT node (M1/M3) — refs that resolve to
    an intermediate or to the PROBLEM node D are rejected (the hypothesis
    stays flat). A conclusion's same-turn ``names_root_node_id`` resolves
    here too, and so does the licence a fix records from it (#2036 D2.3).
    """
    if not ref:
        return None
    if ref.startswith("new_index_"):
        try:
            idx = int(ref[len("new_index_") :])
        except ValueError:
            return None
        node_id = created[idx] if 0 <= idx < len(created) else None
    else:
        node_id = ref if ref in case.causal_nodes else None
    node = case.causal_nodes.get(node_id) if node_id else None
    return node_id if node is not None and node.node_type == NodeType.ROOT else None


def unresolved_root_ref_reason(case: Case, ref: str, created: Sequence[str]) -> str:
    """Why ``resolve_root_ref`` gives None for ``ref`` (#3029)."""
    node_id: str | None = ref
    if ref.startswith("new_index_"):
        try:
            idx = int(ref[len("new_index_") :])
        except ValueError:
            idx = -1
        node_id = created[idx] if 0 <= idx < len(created) else None
    node = case.causal_nodes.get(node_id) if node_id else None
    if node is None:
        return "names no node " + ("of the case" if node_id else "emitted this turn")
    if node.node_type == NodeType.PROBLEM:
        return "names the problem node D, not a root cause"
    return f"names an {node.node_type.value} node, not a root cause"


def _report_unanchored_roots(case: Case, metadata: dict[str, Any]) -> None:
    """One line per hypothesis whose root ref or verdict was not applied (#3029), read
    after the orphan pass. Note: [ref, why|None=declined, old root, [(ref, root, why)]].
    """
    for hyp_id, (ref, why, old, drops) in metadata.pop("hyp_root_notes", {}).items():
        hyp = case.hypotheses.get(hyp_id)
        now = hyp.root_node_id if hyp else None
        suffix = ""
        for sent, named, failed in drops:
            stood = "the engine anchored it to only after this turn's refs"
            failed = failed or (stood if named == now else "it does not stand on")
            sent = f", sent with '{sent}', which {failed}," if sent else ""
            suffix += f" Its root verdict{sent} was not recorded; send it again with the root it is about."
        if why == "refused":  # fm#1091's line was sent at the refusal: extend it
            notices = metadata.get("system_notices", [])
            if suffix and old in notices:
                notices[notices.index(old)] = old + suffix
            continue
        if ref is None:
            line = f"stands on {now}." if now else "has no root."
        elif why and now and now != old:
            line = f"was anchored by the engine to {now}, the emitted root that restates it; its root_node_ref '{ref}' {why}."
        else:
            line = f"was NOT re-rooted onto {ref}: its chain does not reach the problem"
            if why:
                line = f"was NOT {'re-rooted' if old else 'anchored'}: its root_node_ref '{ref}' {why}"
            if now and now != old:
                line += f"; the engine anchored it to {now} instead, the emitted root that restates it."
            else:
                line += f", so it keeps {old}. " if old else ". "
                line += (
                    "Point root_node_ref at a ROOT node."
                    if why
                    else "Link that chain to the problem, then send root_node_ref again."
                )
        _add_system_feedback(metadata, f"Hypothesis {hyp_id} {line}{suffix}")


def _apply_chain_emission(
    case: "Case",
    updates: Any,
    metadata: dict[str, Any],
) -> None:
    """Ingest the LLM's emitted causal chain and link new hypotheses to their
    roots (the emitted chain is the sole source of the causal graph; the
    transitional flag and flat->chain bridge were removed).

    Lazy backward expansion (methodology §5/S3): build the graph from the
    emitted nodes/edges/node-evidence, then set ``root_node_id``/``path`` on
    each hypothesis whose spec carried a ``root_node_ref``. A hypothesis the
    LLM never links stays flat (``root_node_id`` is None) — the graph is
    emission-only, so there is no projection floor.

    Best-effort: an unresolvable ``root_node_ref`` leaves the hypothesis flat
    rather than raising. ``path`` may be ``[]`` when the chain has not yet
    reached ``D`` (still being expanded); the model permits ``root_node_id``
    set with an empty path.

    Chain STRUCTURE — new nodes, edges, deductive validations, and pointing a
    hypothesis at a root (``root_node_ref``, which can re-root a standing
    hypothesis and prune its old chain) — is cause work, accepted only on a
    verified problem (``cause_work_accepted``, read at the status the turn ends
    with, so a turn that verifies the symptom can emit its chain). Evidence
    links onto nodes that already stand follow the rule for links onto
    standing hypotheses and still apply; a link naming a refused same-turn
    node resolves to nothing and is skipped.

    These stamps are dated at the emission's turn (``emission_turn``), a
    replayed bundle's own, not its confirmation (#2537): the nodes and edges
    it ingests, the root attaches (``root_attached_turn``,
    ``root_first_attached_turn``), the deepening's terminal record and a
    recorded verdict's ``root_terminal_turn``, the turn it was first given
    (a re-send extending it keeps it), which a ``True`` lifting a cited
    ``False`` reads (``_past_the_mechanism``). The mirrored root links
    (``linked_at_turn``) keep the current turn; no floor reads them.
    """
    nodes = list(getattr(updates, "causal_nodes_to_add", None) or [])
    edges = list(getattr(updates, "causal_edges_to_add", None) or [])
    deductive = list(getattr(updates, "deductive_validations", None) or [])
    node_links = list(getattr(updates, "node_evidence_links", None) or [])
    root_refs = dict(metadata.get("hyp_root_refs", {}))
    verdicts = dict(metadata.get("hyp_root_verdicts", {}))
    if cause_work_staged(case):
        # Held on the pending revision at step 2d, replayed on confirmation.
        # A re-root sent through hypotheses_to_update is not staged (updates
        # apply while a revision waits), so it is refused rather than lost
        # without a word: the model sends it again once the problem is
        # verified.
        nodes, edges, deductive, node_links = [], [], [], []
        if root_refs or verdicts:
            refuse_cause_work(
                case.case_id,
                metadata,
                kind="chain",
                what=(
                    f"{len(root_refs)} hypothesis root refs, {len(verdicts)} "
                    "root verdicts"
                ),
            )
            root_refs, verdicts = {}, {}
    elif (nodes or edges or deductive or root_refs or verdicts) and not (
        cause_work_accepted(case)
    ):
        refuse_cause_work(
            case.case_id,
            metadata,
            kind="chain",
            what=(
                f"a causal chain ({len(nodes)} nodes, {len(edges)} edges, "
                f"{len(deductive)} deductive validations, {len(root_refs)} "
                f"hypothesis root refs, {len(verdicts)} root verdicts)"
            ),
        )
        nodes, edges, deductive, root_refs, verdicts = [], [], [], {}, {}
    turn = emission_turn(case, metadata)
    created = ingest_emitted_chain(
        case,
        nodes,
        edges,
        node_links,
        turn,
        evidence_created_ids=metadata.get("evidence_slots", []),
        validation_repairs=metadata.setdefault("validation_repairs", []),
    )
    # What a same-turn fix's ``node_ref: new_index_N`` resolves against (#2036).
    metadata["chain_nodes_created"] = list(created)

    def _resolve_root(ref: str | None) -> str | None:
        return resolve_root_ref(case, ref, created)

    # Link each hypothesis to its chain root via the explicit
    # hyp_id -> root_node_ref map (recorded at creation, or on a re-root
    # update when the LLM elaborates a previously-posited hypothesis into a
    # real chain). Re-rooting abandons the hypothesis's old chain; collect any
    # of its now-dead nodes so the elaborated chain does not co-exist with the
    # abandoned degenerate stub for the same cause (the double-representation /
    # orphan-chain divergence).
    def _other_owner(hyp_id: str, root_id: str):
        """The OTHER hypothesis currently rooted at ``root_id``, if any."""
        return next(
            (
                h
                for h in case.hypotheses.values()
                if h.hypothesis_id != hyp_id and h.root_node_id == root_id
            ),
            None,
        )

    def _attach(hyp, root_id: str) -> list | None:
        """Point ``hyp`` at ``root_id``. Returns the path it abandoned (``[]``
        when it abandoned nothing), or None when the move was declined.

        On a RE-ROOT (the hypothesis already had a root) only move it once
        the new chain actually reaches D. Abandoning a working [root, D]
        link for an empty path would strand the hypothesis: the graph is
        emission-only (no projection floor), so nothing would restore the
        link this turn. At creation (no prior root) an empty path is fine —
        there was no link to lose.
        """
        old_root = hyp.root_node_id
        old_path = hyp.path or []
        new_path = chain_path_to_problem(root_id, case)
        if old_root and old_root != root_id and not new_path:
            return None
        attach_root(case, hyp, root_id, new_path, turn)
        return old_path if (old_root and old_root != root_id) else []

    # One cause, one chain (M3/§7.8.1): a chain root belongs to exactly ONE
    # hypothesis. A ref naming a root ANOTHER hypothesis owns is REFUSED —
    # adopting a foreign chain silently re-labels this hypothesis's cause with
    # the owner's statement, and everything derived from the root afterwards
    # (the mirrored support, the node state, the VALIDATED projection back onto
    # the hypothesis, the report's causal map) then speaks about a cause this
    # hypothesis never claimed. Observed live (fm#1091): a cache-exhaustion
    # hypothesis adopted the root of a REFUTED runner-out-of-memory hypothesis,
    # and the resolution summary drew that refuted statement as the validated
    # cause of the problem while the real cause appeared nowhere in the map.
    #
    # Contested refs are settled in a SECOND pass, because the batch is applied
    # in emission order (adds before re-roots) and a root that is owned when we
    # first read it may be FREED by a re-root later in the same batch — the
    # hand-off shape, where the owner deepens onto a new root and the old one
    # becomes the new hypothesis's cause. Judging on first read would refuse a
    # hand-off the model expressed correctly, AND then GC the very chain it
    # handed over.
    # A ref not attached gets a note (#3029), told after the orphan pass.
    abandoned: list[list] = []
    contested: list[tuple[str, str]] = []
    notes: dict[str, list] = metadata.setdefault("hyp_root_notes", {})

    def _settle(hyp_id: str, hyp: Any, root_id: str) -> None:
        old_root = hyp.root_node_id
        freed = _attach(hyp, root_id)
        if freed is None:
            notes[hyp_id] = [root_id, None, old_root, []]
        elif freed:
            abandoned.append(freed)

    for hyp_id, ref in root_refs.items():
        hyp = case.hypotheses.get(hyp_id)
        if hyp is None:
            continue
        root_id = _resolve_root(ref)
        if root_id is None:
            why = unresolved_root_ref_reason(case, ref, created)
            notes[hyp_id] = [ref, why, hyp.root_node_id, []]
            continue
        if _other_owner(hyp_id, root_id) is not None:
            contested.append((hyp_id, root_id))
            continue
        _settle(hyp_id, hyp, root_id)

    for hyp_id, root_id in contested:
        hyp = case.hypotheses.get(hyp_id)
        if hyp is None:
            continue
        owner = _other_owner(hyp_id, root_id)
        if owner is None:  # freed by a re-root above — the hand-off, honored
            _settle(hyp_id, hyp, root_id)
            continue
        hypothesis_root_adoption_refused_total.inc()
        line = (
            f"Hypothesis {hyp_id} was NOT anchored to node {root_id}: "
            f"that node is already the chain root of {owner.hypothesis_id} "
            f"('{(owner.statement or '')[:80]}'). One cause = one chain. "
            f"Emit a NEW root node stating THIS hypothesis's own cause and "
            f"point its root_node_ref at it — or, if the two are the same "
            f"cause, update {owner.hypothesis_id} instead of keeping both."
        )
        _add_system_feedback(metadata, line)
        notes[hyp_id] = [root_id, "refused", line, []]
        logger.info(
            "Refused hypothesis root adoption (fm#1091): %s -> %s owned by %s",
            hyp_id,
            root_id,
            owner.hypothesis_id,
        )

    # GC runs only once every move is settled: a chain abandoned by a re-root
    # may have been ADOPTED by a hand-off in the second pass, and
    # prune_abandoned_nodes drops only what no hypothesis still references.
    for old_path in abandoned:
        prune_abandoned_nodes(case, old_path)

    # The why-stopping verdict lands on the root its own entry named. A verdict
    # whose entry named a root is recorded only when that ref resolved to a
    # ROOT and the hypothesis now stands on it; one whose ref resolved to
    # nothing or to a non-ROOT node, or whose attach or re-root the engine
    # declined or refused, describes a root this hypothesis does not have, so
    # it is dropped rather than pinned on the old root or on one the orphan
    # pass gives it (#2536). A verdict whose entry named no root, whatever
    # another entry of the same hypothesis named, records on the hypothesis's
    # current root; a hypothesis still flat here may gain its root in the
    # orphan pass (``_nudge_ambiguous_orphan_chains``), and the verdict waits
    # for that. A dropped verdict joins its hypothesis's note (#3029). One
    # already recorded is not dropped: the orphan pass carries it to the root
    # it adopts, save INV-48's exceptions (#3028).
    pending: dict[str, tuple] = {}
    for hyp_id, (verdict, cited, named_ref) in verdicts.items():
        hyp = case.hypotheses.get(hyp_id)
        if hyp is None:
            continue
        if named_ref:
            named = _resolve_root(named_ref)
            if named is not None and named == hyp.root_node_id:
                _record_verdict_on_root(case, hyp, verdict, cited, metadata)
                continue
            note = notes.setdefault(hyp_id, [None, None, None, []])
            if note[0] is not None and note[0] in (named_ref, named):
                note[3].append((None, None, None))
            else:  # the verdict's own ref is not the one its note names
                why = not named and unresolved_root_ref_reason(case, named_ref, created)
                note[3].append((named_ref, named, why))
            continue
        if not hyp.root_node_id:
            pending[hyp_id] = (verdict, cited)
            continue
        _record_verdict_on_root(case, hyp, verdict, cited, metadata)
    metadata["hyp_root_verdicts_pending"] = pending

    # B1 (#695): mirror each hypothesis's flat causal SUPPORTS links onto its
    # (now-linked) chain ROOT node. The flat hypothesis_evidence and
    # causal_node_evidence axes are disjoint, so grounding the LLM recorded
    # only on the hypothesis left its root node with zero causal support and
    # uncertifiable. Runs AFTER root_node_id is assigned above and BEFORE the
    # derive_node_states recompute; provides candidate links only (the
    # independence/restatement/AND-gate filters still decide validation).
    mirror_hypothesis_support_to_root_nodes(case, case.current_turn)

    # B2 (#695): resolve the RCC's names_root_node_id placeholder. When the
    # LLM names its cause's root as a same-turn new_index_N ref, ingest
    # resolved that ref for nodes/evidence/hypotheses but not for the RCC —
    # it persisted as the placeholder, and Tier-1 RCC->hypothesis attribution
    # (link_llm_rcc_to_cause) could never match a real cn_ id, so
    # validated_hypothesis_id stayed null. Resolve it here against the same
    # `created` list, on the AUTHORING turn only (the placeholder indexes
    # THIS turn's emission; a prior-turn placeholder would mis-resolve). A
    # ref that resolves to a non-root / unknown node becomes None — an honest
    # "unnamed" that falls through to the Tier-2 lexical fallback.
    if metadata.get("rcc_authored_this_turn") and case.root_cause_conclusion:
        named = getattr(case.root_cause_conclusion, "names_root_node_id", None)
        if named and named.startswith("new_index_"):
            case.root_cause_conclusion.names_root_node_id = _resolve_root(named)

    # Deductive validation (§7.1.1): resolve the ROOT survivors the LLM
    # certified as the sole survivor of an EXHAUSTIVE differential. The
    # resolved id set is the exhaustiveness assertion (guard #1 — the one the
    # engine cannot compute); it is stashed for the assessment recompute, which
    # runs ``validate_by_exclusion`` AFTER ``derive_node_states`` has settled the
    # siblings' states so the "all-but-survivor absolutely refuted" guard can be
    # checked. ``_resolve_root`` enforces ROOT-only (a survivor must be a root
    # cause); an unresolvable/non-root ref is silently dropped.
    survivor_ids: set[str] = set()
    for dv in deductive:
        root_id = _resolve_root(getattr(dv, "survivor_node_ref", None))
        if root_id is not None:
            survivor_ids.add(root_id)
    if survivor_ids:
        metadata["deductive_survivor_ids"] = survivor_ids


def _record_verdict_on_root(
    case: "Case", hyp: Any, verdict: bool, cited: list, metadata: dict[str, Any]
) -> None:
    """Record ``verdict`` on ``hyp``'s root. A verdict stands only on a cited
    row that qualifies (D6, #3382): ``True`` on a row showing how the state
    came to be (``_terminal_basis``, from the root's floor), ``False`` on a
    row showing a mechanism that produces it again (``_mechanism_basis``,
    any row on record: the mechanism need not postdate the root). Its new
    rows extend a standing verdict of the same value, and one that adds
    none leaves it as it is. The rows it cited are then named as not
    qualifying when none qualifies and none already stands in the verdict: a
    verdict the orphan pass carried stands on rows that may predate the
    root's floor (#3028). One citing none that qualifies on a root without a
    standing verdict of that value is refused with a feedback line and leaves
    the root's verdict as it was."""
    node = case.causal_nodes.get(hyp.root_node_id or "")
    if node is None or node.node_type != NodeType.ROOT:
        return
    basis = _terminal_basis if verdict else _mechanism_basis
    kept, refused = basis(case, node, cited)
    if verdict and node.re_produced:
        kept, refused = _past_the_mechanism(node, kept, refused, case)
    standing = (
        list(node.metadata.get("root_terminal_evidence_ids") or [])
        if node.root_terminal is verdict
        else []
    )
    if kept or standing:
        added = [ref for ref in kept if ref not in standing]
        if added or not standing:
            # Dated when first given: an extension keeps the turn (#3382).
            first = node.metadata.get("root_terminal_turn")
            turn = (
                first
                if standing and isinstance(first, int)
                else emission_turn(case, metadata)
            )
            node.record_root_terminal(verdict, standing + added, turn)
        if refused and not kept and not set(cited) & set(standing):
            record_decision(
                metadata,
                NoticeCode.ROOT_TERMINAL_NOT_QUALIFYING,
                node_id=node.node_id,
                refused=refused,
            )
        return
    record_decision(
        metadata,
        NoticeCode.ROOT_TERMINAL_REFUSED,
        node_id=node.node_id,
        posited_turn=terminal_floor(case, node),
        refused=refused,
        verdict=verdict,
    )


def _past_the_mechanism(
    node: Any, kept: list, refused: list, case: "Case"
) -> tuple[list, list]:
    """While a cited ``False`` stands on ``node``, a ``True`` lifts it only on
    a row recorded after that verdict's turn that it does not cite (#3382):
    the row showing the mechanism, or one on record beside it when the
    verdict was given, cannot show the mechanism stopped."""
    mechanism = set(node.metadata.get("root_terminal_evidence_ids") or ())
    since = node.metadata.get("root_terminal_turn")
    if not mechanism or not isinstance(since, int):
        return kept, refused
    turns = {e.evidence_id: e.collected_at_turn for e in case.evidence}
    out = []
    for ref in kept:
        if ref in mechanism:
            refused.append(f"{ref} (the row the not-terminal verdict cites)")
        elif turns.get(ref, since + 1) <= since:
            refused.append(
                f"{ref} (recorded at turn {turns[ref]}, not after the "
                f"not-terminal verdict at turn {since})"
            )
        else:
            out.append(ref)
    return out, refused


def _cited_rows(case: "Case", cited: list, floor: int | None) -> tuple[list, list]:
    """``cited`` split into the rows that qualify as a verdict's basis and why
    each other does not: a non-engine causal_evidence row on record, and, with
    a ``floor``, recorded (``collected_at_turn``, not the upload's date) at or
    after it."""
    rows = {e.evidence_id: e for e in case.evidence}
    kept, refused = [], []
    for ref in dict.fromkeys(cited):
        row = rows.get(ref)
        if row is None:
            refused.append(f"{ref} (not on record)")
        elif row.category != EvidenceCategory.CAUSAL_EVIDENCE:
            refused.append(f"{ref} ({row.category.value}, not causal_evidence)")
        elif row.collected_by == ENGINE_EVIDENCE_AUTHOR:
            refused.append(f"{ref} (recorded by the engine)")
        elif floor is not None and row.collected_at_turn < floor:
            refused.append(
                f"{ref} (recorded at turn {row.collected_at_turn}, before the "
                "root, or a root it deepens, was posited)"
            )
        else:
            kept.append(ref)
    return kept, refused


def _terminal_basis(case: "Case", node: Any, cited: list) -> tuple[list, list]:
    """The rows a ``True`` verdict on ``node`` cites, split into those that
    qualify and why each other does not (``_cited_rows``) from
    ``terminal_floor``, which a staged turn replayed after its revision is
    confirmed dates at its own turn (``emission_turn``, #2537), so the same
    emission counts. This is a floor: it cannot judge what the row says, so a
    row showing only that the state exists still qualifies."""
    return _cited_rows(case, cited, terminal_floor(case, node))


def _mechanism_basis(case: "Case", node: Any, cited: list) -> tuple[list, list]:
    """The rows a ``False`` verdict on ``node`` cites (#3382): any non-engine
    causal_evidence row on record (``_cited_rows``, no floor). A mechanism
    shown before the root was posited still produces its state again."""
    return _cited_rows(case, cited, None)


def _nudge_ambiguous_orphan_chains(case: "Case", metadata: dict[str, Any]) -> None:
    """Run the orphan-chain resolution post-pass. ``resolve_orphan_chains``
    re-attaches any UNAMBIGUOUS double-representation in place (T1); for the
    ambiguous remainder it returns the orphan + its candidate hypotheses,
    which we surface to the LLM next turn via ``system_feedback`` (T2a) so it
    re-roots or declares the chain separate — the engine does not guess.

    A verdict whose entry named no root, sent with a hypothesis that was still
    flat at chain emission, is recorded on the root T1 gave it (#2036), or told
    dropped when T1 gave it none (#3029)."""
    ambiguous = resolve_orphan_chains(case, turn=emission_turn(case, metadata))
    notes = metadata.setdefault("hyp_root_notes", {})
    for hyp_id, (verdict, cited) in (
        metadata.pop("hyp_root_verdicts_pending", None) or {}
    ).items():
        hyp = case.hypotheses.get(hyp_id)
        if hyp is not None and hyp.root_node_id:
            _record_verdict_on_root(case, hyp, verdict, cited, metadata)
        elif hyp is not None:
            notes.setdefault(hyp_id, [None, None, None, []])[3].append((None,) * 3)
    _report_unanchored_roots(case, metadata)
    if not ambiguous:
        return
    lines = [
        "Unlinked causal chain(s) may restate an existing hypothesis. If a "
        "chain and a hypothesis are the SAME cause, re-root the hypothesis "
        "onto the chain (set its root_node_ref); if they are different "
        "causes, keep them separate:"
    ]
    for orphan in ambiguous[:3]:
        cands = "; ".join(orphan["candidate_hypotheses"][:2])
        lines.append(
            f"- chain root '{orphan['statement'][:80]}' ~ hypothesis '{cands[:120]}'"
        )
    _add_system_feedback(metadata, "\n".join(lines))
