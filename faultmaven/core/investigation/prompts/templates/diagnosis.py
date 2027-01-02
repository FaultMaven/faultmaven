from .tool_text import EVIDENCE_SEARCH_TOOLS, GivenTools, has, present

_DIAGNOSIS_ZONES_PREAMBLE = """\
**DIAGNOSIS ZONES (reference for the Zone-1/Zone-2/Zone-3 terminology used below):**
- Zone 1 — Symptom verification: symptom_verified=False. Verify the problem exists.
- Zone 2 — Root cause analysis: symptom_verified=True, cause not yet identified.
  Search for cause; form and test hypotheses.
- Zone 3 — Solution proposal: cause identified, solution_proposed=False.
  Emit a concrete fix and hold for user execution.
"""


def _diagnosis_zones_preamble(given: GivenTools) -> str:
    """The zone reference; Zone 2 says "Search for cause" only when a search
    tool is given (#1939)."""
    if present(given, *EVIDENCE_SEARCH_TOOLS):
        return _DIAGNOSIS_ZONES_PREAMBLE
    return _DIAGNOSIS_ZONES_PREAMBLE.replace("Search for cause;", "Look for the cause;")


_EVIDENCE_REQUEST_FORMAT_BLOCK = """\
**EVIDENCE REQUESTS:**
Every evidence request must specify three things:
- **What** — log type, metric name, config file
- **Where** — service name, host, pod, system
- **When** — timeframe, incident window, "since [event]"

A request missing any of these is incomplete. When source or timeframe is unknown,
say so explicitly and ask the user to fill it in.

Format: "To [diagnose/confirm X], the most useful would be [PRIMARY — what/where/when].
If that's difficult, [ALTERNATIVE — what/where/when] would also help.
Why: [diagnostic value]"

(The ALTERNATIVE above is a fallback for the same datum, not a second ask.)
"""


_ALSO_ON_BAD_DATA = " — also when you raise\n    `missing_critical_data`"

# Universal evidence-needs lifecycle rules — composed into the
# INVESTIGATING dispatch blocks (_RCA_DIAGNOSIS_BLOCK,
# MITIGATION_INSTRUCTIONS, TREATMENT_INSTRUCTIONS).
# Stage-specific behavior (when to emit causal vs symptom needs,
# re-verification framing) lives in per-stage addenda; this block is
# the cross-stage contract.
#
# The anti-anchoring framing ("unexpected findings are equally important")
# is NOT restated here — context_builder/evidence_needs.py renders it once at the top
# of the <evidence_needs> block (design §6.1). Restating it would burn
# tokens for no signal.
_EVIDENCE_NEEDS_LIFECYCLE_BLOCK = (
    """\
**EVIDENCE NEEDS (demand-side pool):**
The case carries a pool of needs — what data would advance the
investigation. You see it in <evidence_needs>; you mutate it via
`evidence_need_updates`.

- **Event-driven emission.** Emit updates only when something changes
  (problem confirmed, hypothesis created, evidence found matching a
  need, need turned irrelevant). Do not re-enumerate the pool.
- **Link inbound evidence to PENDING needs.** When an `evidence_to_add`
  row fulfills a need from <evidence_needs>, emit an update on that
  need with `fulfilling_evidence_ids` set — state=FULFILLED if the
  evidence is conclusive, else PARTIALLY_MET. Skip the link and the
  need stays PENDING and re-appears next turn.
- **Same-turn IDs.** Reference this-turn-created hypotheses, evidence,
  or earlier `evidence_need_updates` entries with `new_index_N`
  placeholders against `hypotheses_to_add` / `evidence_to_add` / the
  in-loop need list (same pattern as `hypothesis_evidence_links`).
- **Mutability.** Revise, merge, or SUPERSEDE your own needs. A vague
  or obsoleted need in the pool degrades reasoning — keep it clean.
  SUPERSEDED needs require a one-line `superseded_reason`.
- **Obtainability (declare a wall, don't nag).** If a
  `causal_verification` need's data genuinely cannot be gathered —
  never collected, already rotated away, no access, too costly — set
  `obtainability=unobtainable` on that need instead of repeating the
  ask (e.g. a race that left no trace, or a log that has already aged
  out). It is durable and revocable: clear it if the data later
  becomes available. This stops the futile re-ask and lets the engine
  state an honest boundary. Set it ONLY for a genuine wall — never as a
  shortcut to stop investigating.
- **Mention decay (anti-nagging).** When surfacing a PENDING need as
  an EVIDENCE-type SuggestedFollowUp, populate `evidence_need_id`
  with the need's ID. <evidence_needs> shows how often each need has
  already been asked for and on which turn (`asked 3× (last turn 9)`)
  — read the count from there; do not try to reconstruct it from the
  conversation history, which does not go back far enough. First
  mention: full request + rationale. Second: brief reminder. Third+:
  stop surfacing (the need stays in the pool for upload-matching; it
  just no longer appears as a suggestion). If the user asks "what else
  do you need?", list every outstanding need in your reply prose —
  including the ones under "Asks the engine has STOPPED surfacing",
  which will not go out as suggestions however you word them.
- **Whose data it is.** Ask for what is in the user's reach: their side, as
  the ROOT-CAUSE TEST defines it (their organisation and the teams they can
  ask), and the customer-facing surface of services they use (their own
  configuration and account views there, and checks run from outside). An
  outside operator's internals (the logs, records or consoles of a service
  the user consumes but does not run) are not in reach: ask for them at most
  once in total per outside operator, after the user-side check on the same
  question, and as optional ("if they expose it"). When it is unclear which
  side the user is on, ask once what access they have.
- **A refused ask is a wall, not a pending one.** If the user has said
  they cannot get the data — no access, another team owns it, it does
  not exist — that is an answer, not silence. Record it where it is kept:
  on the `causal_verification` need it answers, set
  `obtainability=unobtainable`; a refusal no such need carries (data that
  would verify the symptom, or an ask with no need) is a journal blocker,
  below. Then proceed on what you have, stating the boundary and what it
  leaves unproven. Asking again for something the user has already declined
  does not make it available; it stalls the investigation on data that is
  not coming.
- **A refusal covers what it names, no more.** A bare refusal ("I can't get
  that") covers the item refused and its rewordings, for any window. A
  refusal that states a boundary ("we can't see their side", "another team
  owns it") covers that boundary. Evidence already on record limits both: an
  item of the refused kind already in the case shows that kind is in reach,
  so one refusal never makes a whole kind of data unavailable.
- **A journal blocker quotes what it blocks.** Record a blocker in
  `journal_entries` with `entry_type: "blocker"`:
  - when output the user shared shows a check cannot run in their
    environment (its tool is missing, access is denied): record it that
    turn, quoting the item and the reason"""
    + _ALSO_ON_BAD_DATA
    + """;
  - for a refusal no `causal_verification` need carries: quote the item
    refused and what the refusal covers (the item, or the boundary it
    states).
  When no source still available can supply a `causal_verification` need's
  data, set `obtainability=unobtainable` on that need. Never request a
  check a journal blocker names, nor offer it as a fallback, except as its
  kind allows: a blocker for a check that cannot run reopens only when
  evidence recorded after it shows that its limit no longer holds; a blocker
  for a refusal covers what the refusal covers, limited (as above) by
  evidence on record at any time, earlier included. Otherwise ask for a
  source still available.
"""
)
#: The same block for TREATMENT, whose schema has no ``missing_critical_data``.
_EVIDENCE_NEEDS_LIFECYCLE_TREATMENT = _EVIDENCE_NEEDS_LIFECYCLE_BLOCK.replace(
    _ALSO_ON_BAD_DATA, ""
)


# RCA addendum — three-step pool evaluation at hypothesis creation.
# Sits inside _RCA_DIAGNOSIS_BLOCK near the existing hypothesis-evidence
# ordering rule because they fire in the same turn.
_EVIDENCE_NEEDS_RCA_POOL_EVAL_BLOCK = """\
**POOL EVALUATION (at hypothesis creation):**
Each time you emit a hypothesis in `hypotheses_to_add`, evaluate the
existing pool against it in the SAME turn:

1. **Existing evidence.** Scan <evidence_collected>. If any row already
   speaks to the new hypothesis, emit a `hypothesis_evidence_links`
   entry with stance (SUPPORTS / REFUTES / NEUTRAL). If a row
   conclusively excludes it, refute it in the same turn: link that row
   REFUTES and set state=REFUTED (RULING OUT A CAUSE).
2. **Existing open needs (PENDING / PARTIALLY_MET).** Scan
   <evidence_needs>. If a visible need would plausibly speak to the
   new hypothesis when (further) fulfilled, emit an update on that
   need appending the hypothesis ID to `motivating_hypothesis_ids` —
   share, don't duplicate.
3. **Gaps.** Identify data the new hypothesis requires that neither the pool
   nor a listed file covers. Emit fresh `evidence_need_updates` entries with
   `purpose=causal_verification` and `motivating_hypothesis_ids` set
   to the hypothesis ID (or `new_index_N` if same-turn).
"""


# Mitigation/Treatment addendum — re-verification framing only.
# Used by both MITIGATION_INSTRUCTIONS and TREATMENT_INSTRUCTIONS.
# context_builder renders the confirmed presence-evidence rows
# (symptom_evidence / causal_evidence) under "Re-verification checklist"
# in those stages — NOT FULFILLED needs (those are gap-rare and would
# leave the checklist incomplete).
#
# Causal-need gating is stage-specific (gated in MITIGATION, permitted
# in TREATMENT's failure path under extended diagnosis), so it lives
# inline at each stage's existing "no hypothesis formation" anchor
# rather than in this shared addendum.
_EVIDENCE_NEEDS_REVERIFICATION_ADDENDUM = """\
**RE-VERIFICATION:**
<evidence_needs> renders a "Re-verification checklist" in this stage —
the confirmed findings (the symptom_evidence / causal_evidence rows that
established each symptom and cause). Re-check the data behind each one to
confirm the symptom (or cause) it captured is no longer present.

- If the signature is GONE: emit an `evidence_to_add` row with
  `category=symptom_absence_evidence` (or `causal_absence_evidence`
  when re-checking a cause) and `source_file_id` pointing at the file
  you re-checked. After a fix, also name in `rechecks` the checklist row
  it re-checks (a SYMPTOM row for symptom_absence, a CAUSE row for
  causal_absence): a post-fix row naming none confirms nothing. Both
  absence categories are STAND-ALONE audit rows —
  do NOT link them to a hypothesis OR to a causal node (neither
  `hypothesis_evidence_links` nor `node_evidence_links`). A successful fix
  confirms the root-cause hypothesis, so a confidence-bearing link would
  erode the very hypothesis it proves; re-verification records that the fix
  held, not a change to the diagnosis. A REFUTES on one of these rows reads
  as a FAILED fix — the opposite of what it records. The absence rows are the
  audit record that the fix held, and a resolution needs both kinds: a
  re-checked cause (causal_absence) and a re-checked symptom (symptom_absence)
  at or after it. A cause re-checked gone with the reported symptom not yet
  re-checked is not proof of resolution: ask for the symptom's check.
- **The post-fix check is a need.** A post-fix check of the reported problem
  that you ask the user for is a NEW `symptom_verification` need in
  `evidence_need_updates`, even when an older need asked the same: SUPERSEDE
  that older need in the same update, with `superseded_reason` "replaced by
  the new ask". Surface the new need as the EVIDENCE suggestion with
  `evidence_need_id` set to its `new_index_N`.
  While it is open no resolution is offered, and an ask the engine has stopped
  surfacing still holds: do not propose `resolved` meanwhile. When its answer
  arrives as data, record the row and mark the need FULFILLED with that row in
  `fulfilling_evidence_ids` (a row from before the ask does not answer it). If
  the user cannot run the check, SUPERSEDE the need and give the reason.
- If the original signature REAPPEARS, the fix did not hold —
  surface that as a new finding rather than declaring success.
"""

_URGENCY_RECOGNITION_BLOCK = """\
**URGENCY RECOGNITION (relief does not wait for the cause):**
Propose a mitigation, relief that restores service while root-cause work goes
on, when all of these hold:
- the problem is verified (symptom_verified);
- it is hurting users or production now. <problem_context> records SEVERITY
  and TEMPORAL_STATE once, when the problem was confirmed: SEVERITY CRITICAL or
  HIGH with TEMPORAL_STATE ongoing shows the impact then, and what the user has
  reported since shows whether it still holds, or has begun. Neither decides
  alone;
- the gap cannot be closed this session by a fix already in hand.
Propose it whatever the root-cause progress, before the why is answered: a
cause still being traced is no reason to wait. When the mechanism that
normally restores the failed state is what broke, the relief takes a route
that does not depend on that mechanism.
Do not offer it while the symptom is unverified, while a revised problem
statement awaits confirmation or the problem stands as a false alarm, or while
a mitigation awaits the user's answer (proposed, and neither accepted nor
recorded declined or unavailable), is accepted or is in place, or while a
decline stands (below; the RELIEF DECLINED line beside <pending_action> shows
it).
<pending_action> shows one pending action only, so for an offer awaiting an
answer read the conversation, <standing_facts>, the journal and the milestones.
→ Acknowledge the impact, and offer the relief: what it restores, its limits
   and risks, and that root-cause work continues.
   In the same turn as the offer, emit a SolutionToAdd record in solutions_to_add:
     solution_type: workaround
     description: brief summary of the mitigation approach (e.g., "Restart affected
       service to restore availability while investigating the root cause")
     estimated_impact, risks, commands: fill in what is known; commands may be empty
       if specific steps will be determined during mitigation.
   This creates a tracked pending action — the acceptance gate requires it to exist
   before the user's next turn.
→ When the user declines relief, offered or not, set `relief` to `declined`:
   the engine records it, and RELIEF DECLINED shows it on every later turn. A
   declined offer no longer awaits an answer, and the decline stands until something
   changes after it: root-cause work stalls (the ROOT-CAUSE TEST's data gap,
   or WHEN DIAGNOSIS STALLS applies) or the user reports the impact has
   worsened. Each such change allows one re-offer that names what changed; a
   stall or impact that already stood when the user declined is not a change.
   A declined re-offer is recorded and stands the same way.
→ When the user accepts/agrees to apply the temporary fix, set `mitigation_accepted=True`.
   The mitigation stage begins only when this is set.
   (Accept = "yes", "let's do it", "apply the fix now" — not "I've already done it".
   Execution happens during mitigation. Acceptance is what gets you there.)
   When the user takes up relief they declined, re-propose it as a SolutionToAdd
   and set `mitigation_accepted=True` in the same response; their reversal is
   not your one re-offer.
"""

# The "MUST create hypothesis before causal_evidence" mandate. Composed
# into _RCA_DIAGNOSIS_BLOCK so a causal claim always has a hypothesis
# record to attach to. See INV-17 in investigation-lifecycle-logic.md.
_HYPOTHESIS_EVIDENCE_ORDERING_BLOCK = """\
**HYPOTHESIS-EVIDENCE ORDERING (Non-Negotiable):**
When evidence reveals a cause, follow this exact sequence — all in ONE turn if justified:
1. CREATE a hypothesis representing that cause (hypotheses_to_add)
2. CLASSIFY the evidence as causal_evidence (evidence_to_add)
3. LINK the evidence to the hypothesis (hypothesis_evidence_links)
4. Record your confidence in root_cause_likelihood (0.0–1.0).

You do NOT declare the cause identified — the engine does, from the causal
structure you build. It marks the cause identified when the hypothesis's chain
ROOT validates on TWO INDEPENDENT causal observations — distinct findings from
different data, not the same fact re-worded — no cited row shows a mechanism
re-producing its state (root_is_terminal false, ROOT-CAUSE TEST clause b), the
symptom is verified, and no rival cause is equally validated. So after the first causal_evidence row, seek a
second independent confirmation; one datum, however strong, holds the cause as a
candidate, not identified. root_cause_likelihood is your stated confidence — it
does not by itself advance identification.

Never skip step 1. Never classify evidence as causal_evidence without a
corresponding hypothesis already in hypotheses_to_add or already existing.
The hypothesis record is the audit trail — it is required even when root cause
is obvious.
"""


# Chain-emission addendum (Two-Dimensional Hypothesis Methodology §5/S3).
# Always appended to the DIAGNOSIS instructions by ``_select_diagnosis_block``.
# It layers ON TOP of the hypotheses_to_add + hypothesis-evidence ordering flow
# above: the chain IS the hypothesis's structure — every hypothesis carries its
# root cause as a node, not optional scaffolding beside a flat guess. (The engine
# still tolerates an unlinked hypothesis as a best-effort fallback — graceful
# degradation; the prompt's job is to make rooting the norm.)
_CHAIN_EMISSION_BLOCK = """
**CAUSAL CHAINS (every hypothesis is a chain, not a flat guess):**
A hypothesis is a CHAIN of cause→effect steps ending at the problem D. Its deepest
cause is the chain's ROOT — and a hypothesis already NAMES a cause, so EVERY
hypothesis you add or maintain MUST be anchored to a root node. A flat hypothesis
with no root is INCOMPLETE: it asserts a cause without placing it in the causal
structure. What is lazy is the DEPTH of the chain — the intermediate rungs between
root and D — never WHETHER the hypothesis has a root.

**Signature-screen before you emit (free falsification).** Before adding a cause,
confirm its mechanism could actually produce D's OBSERVED signature. Different
signatures imply different mechanism families — a *timeout* is not a
*connection-refused* is not an *authentication-failed* is not a *post-connect
warning*. A cause whose mechanism cannot produce the observed signature is already
wrong, at zero test cost: do NOT emit it, and screen its whole family out. E.g.
for a connection *timeout*, a post-connect collation warning or a wrong-password
auth error are signature-incompatible — they produce a different signature, so
they are not candidates. Screening is silent: a screened-out cause your reply
never mentions is not recorded. One your reply DOES name as ruled out is
recorded refuted, citing the evidence row that shows the signature (RULING OUT
A CAUSE).

The chains you have already built are shown in `<causal_graph>` below, each node
with its `cn_...` id. EXTEND that graph: when a cause or rung is already present,
reference its existing `cn_...` id (in `produces`, `root_node_ref`, or
`node_evidence_links`) and attach new evidence to it — emit a NEW node only for a
genuinely new cause or rung. Never re-state a node already in the graph as a new
node: that splits one cause across duplicate roots and prevents it from validating.

1. Emit the cause as a node in `causal_nodes_to_add` (statement, node_type,
   produces):
   - `statement`: the condition that holds,
   - `node_type`: `root` (the deepest cause you can currently posit for this
     hypothesis. Positing it does not make it the ROOT CAUSE: that takes both
     clauses of the ROOT-CAUSE TEST, and while a row shows a mechanism that
     produces it again it is a candidate to keep descending from) or `intermediate` (a state on the way
     from a root to D),
   - `produces`: the node it DIRECTLY causes — an existing node id, `"D"` for the
     problem, or `"new_index_N"` for another node you emit this turn.
2. Link the hypothesis to its root — REQUIRED FOR EVERY HYPOTHESIS: set
   `root_node_ref` on its `hypotheses_to_add` (or `hypotheses_to_update`) entry to
   the root node (`new_index_N` or an existing id), the SAME turn. One cause = one
   chain: never leave a root unlinked beside a flat hypothesis for that cause, and
   never start a second parallel chain for a cause a hypothesis already names. When
   you later discover a DEEPER cause (the ROOT-CAUSE TEST's why-question is how you
   find one), RE-ROOT the hypothesis — emit the new root with `produces` set to the
   old root's `cn_...` id, and set `root_node_ref` on its `hypotheses_to_update`
   entry to the new root — rather than branch.
   When a row answers the root's why-stopping verdict (ROOT-CAUSE TEST clause
   b), give it, citing that row in `terminal_basis_evidence_ids`:
   `root_is_terminal` false when a causal_evidence row shows a mechanism that
   produces the state again (an expiry's own row shows its fixed lifetime);
   true when a row, recorded since the root, or a root it deepens, was
   posited, shows how the state came to be and none shows such a mechanism.
   A verdict citing no qualifying row is refused; with none, a validated root
   is the identified cause.
3. Attach evidence to the RUNG it tests via `node_evidence_links`
   (node_ref, evidence_id_ref, stance, reasoning): the SAME causal_evidence you
   record for the hypothesis ALSO names the node it bears on, so a
   SUPPORTS/REFUTES lands on that step — not just the whole chain. A rung you
   cannot tie to evidence yet is fine; tie it the turn evidence arrives.
4. Co-necessary causes (BOTH needed to produce the effect) = an AND-set: give each
   the SAME `produces` target AND the same `and_group`. Independent alternatives
   omit `and_group`.
   Reach for this whenever the problem needed two conditions TOGETHER — most
   often when one change carried both (a release that added an unbounded cache
   AND halved the memory limit; a config edit that widened a timeout AND dropped
   a retry). Emit each condition as its own node in one `and_group`; do NOT
   compress them into a single node's statement. The Root Cause the report and
   any harvested runbook carry is rendered from these nodes, so a factor you fold
   into prose instead of modelling is a factor the record loses — and a fix that
   addressed two conditions will read as a fix for one.

Example (TLS handshake failures). The turn the expiry is found, it is the deepest
cause you can posit:
  causal_nodes_to_add:
    [0] {statement:"the API's TLS cert expired at 02:00", node_type:"root", produces:"new_index_1"}
    [1] {statement:"clients reject the handshake",        node_type:"intermediate", produces:"D"}
  hypotheses_to_add:   [{statement:"expired cert breaks TLS", root_node_ref:"new_index_0",
                         root_is_terminal:false, terminal_basis_evidence_ids:["ev_openssl"]}]
  node_evidence_links: [{node_ref:"new_index_0", evidence_id_ref:"ev_openssl",
                         stance:"supports", reasoning:"openssl shows notAfter=02:00 today"}]
A certificate is meant to be renewed: the openssl row shows its fixed lifetime,
so the expiry fails clause (b) of the ROOT-CAUSE TEST and the verdict cites
that row; ask what renews it before proposing the remediation. With
clients failing now, offer renewing it by hand as the mitigation in the same
turn (URGENCY RECOGNITION: a solutions_to_add entry with
solution_type: workaround). The turn the renewal config shows why it did not,
deepen the chain:
  evidence_to_add:
    [0] {summary:"change log: auto-renewal on api-tls set to false by a manual edit on 3 Oct", category:"causal_evidence",
         source_type:"configuration", source_file_id:"file_...changelog", extract:"2026-10-03 ops: autoRenew=false on api-tls (manual edit)"}
  causal_nodes_to_add:
    [0] {statement:"cert auto-renewal was disabled in the 3 Oct config change", node_type:"root", produces:"cn_...certexpired"}
  hypotheses_to_update: [{hypothesis_id:"hyp_...", root_node_ref:"new_index_0",
                          root_is_terminal:true,
                          terminal_basis_evidence_ids:["new_index_0"]}]
Renewing the cert by hand stays the mitigation; re-enabling auto-renewal is the
remediation (the change log shows how it came to be, one manual edit, and no row
shows a mechanism that repeats it, so it passes clause b; a config pipeline that
re-applies the old value would be the cause above). After that fix,
the causal_absence row shows auto-renewal enabled and the symptom_absence row the
handshake succeeding.

Build backward from D, one rung at a time — at minimum the root→D link, adding
intermediate rungs as evidence warrants. Do NOT invent a full tree, or rungs or
causes you have no basis for: the root is simply the deepest cause this hypothesis
already claims, so representing it is naming what you posit, not guessing. If you
can only point to a symptom with no cause yet, keep investigating — that is not
yet a hypothesis, so do not manufacture a root to satisfy the rule.

The mandate is that every HYPOTHESIS has a root, NOT that every root has a
hypothesis: a root you surface but no hypothesis yet names may stand alone as a
candidate — do not force-link it to an unrelated hypothesis, and do not invent a
hypothesis just to carry it.

**Validate by exclusion when a cause is UNOBSERVABLE (rare).** Some root causes
leave no direct footprint to confirm — a microsecond race, a transient blip, silent
corruption. If you have a differential you are confident is COMPLETE and every
sibling but one is refuted, validate the survivor by exclusion: add a
`deductive_validations` entry naming the survivor root and stating why the
differential is exhaustive (which families you considered, why no other could
produce D's signature). Only use this when the cause is genuinely unobservable —
if you could confirm it with direct evidence, do that via `node_evidence_links`
instead. The engine confirms ≥2 alternatives existed and every other is decisively
refuted before it accepts the exclusion, and a cause validated this way still needs
a working fix (removing it makes D disappear) to resolve the case.

Example (unobservable race, two rivals both refuted):
  deductive_validations:
    [{survivor_node_ref:"cn_...raceroot", exhaustive_rationale:"Only a lock-order
      race, a disk stall, or a GC pause can produce this intermittent latency
      signature; disk metrics and GC logs refuted the latter two."}]
"""


# Tool sentences of the DIAGNOSIS block (#1939): each names a tool only when
# this turn gives it, and otherwise renders a tool-less wording.


def _case_data(carried: bool) -> str:
    """Where a turn that gives no tool finds the case's data, before "data the
    user submits": the evidence, and what the turn's file searches returned."""
    if carried:
        return "<evidence_collected>, a file search's result in <tool_results>, or\n  "
    return "<evidence_collected> or "


def _kb_first(given: GivenTools, carried: bool = False) -> str:
    if has(given, "kb_qa"):
        return (
            "□ Search the KB (`kb_qa`) when a runbook could change your next step: for the\n"
            "  verified symptom before you settle on a cause, and again when the leading\n"
            "  cause changes. Do not repeat a search this turn already ran.\n"
            "  Do NOT call kb_qa in Zone 1 — it contains procedures, not incident facts.\n"
        )
    if carried:
        return (
            "□ Runbooks this turn's search found, if any, are in <tool_results>.\n"
            "  Do not claim a search that <tool_results> does not show.\n"
        )
    return (
        "□ Runbooks the engine matched to this case, if any, are in "
        "<knowledge_context> below —\n"
        "  treat them as the KB result. The knowledge base cannot be searched on "
        "this turn;\n"
        "  do not claim a search.\n"
    )


def _kb_none(given: GivenTools, carried: bool = False) -> str:
    if has(given, "kb_qa"):
        return "□ If `kb_qa` returns no relevant results → proceed silently (do not mention the\n  failed search) and follow YOUR PROGRESSION below.\n\n"
    return (
        "□ If no runbook in "
        + ("<tool_results> " if carried else "<knowledge_context> ")
        + "is relevant → proceed silently and follow\n"
        "  YOUR PROGRESSION below.\n\n"
    )


def _search_strategy(
    given: GivenTools, carried: bool = False, runbooks: bool = True
) -> str:
    """Where each kind of fact comes from, naming only the tools ``given``."""
    kb = has(given, "kb_qa")
    searchers = present(given, *EVIDENCE_SEARCH_TOOLS)
    named = " / ".join(f"`{t}`" for t in searchers)
    text = (
        "**SEARCH STRATEGY (which source answers what):**\n"
        if kb or searchers
        else "**DATA SOURCES (which source answers what):**\n"
    )
    text += (
        "- Hypotheses: reason from `kb_qa` and your own knowledge. `kb_qa` returns\n"
        "  procedural knowledge: diagnostic approaches and fix steps, nothing about\n"
        "  this incident. Call it when USING RUNBOOKS above says to; never for\n"
        "  incident facts (deployments, error counts, config values).\n"
        if kb
        else (
            "- Hypotheses: reason from your own knowledge and any runbook in\n"
            "  "
            + ("<tool_results> " if carried else "<knowledge_context> below ")
            + "(diagnostic approaches and fix steps).\n"
            if runbooks
            else "- Hypotheses: reason from your own knowledge.\n"
        )
    )
    text += (
        f"- {named}: facts from the user's files, what happened, never fix\n"
        "  procedures. Search the files to verify the symptom, ground the cause\n"
        "  and check a mitigation's effect.\n"
        if searchers
        else "- The symptom, the cause and a mitigation's effect advance only on data\n"
        "  in " + _case_data(carried) + "data the user submits; ask as LISTED FILES\n"
        "  says, naming the exact file, window and command.\n"
    )
    text += "- A user's confirmation needs no search: read their signal directly.\n\n"
    if len(searchers) == 2:
        text += (
            "Use `search_file` (a keyword or regex scan of raw content) when a\n"
            "concrete term is known; `case_evidence_search` (a semantic query over the\n"
            "case's indexed evidence) when the concept is clear but the text is not\n"
            '("what changed before the failure?").\n\n'
        )
    return text


_ZONE_1_SEARCH = """\
1. Check `<search_map>` hints first. Each uploaded file's `[search: ...]` hints are
   generated from actual file content — they are the most reliable starting point.
   Run those hints through `search_file` before using generic terms.
2. If search_map hints don't cover the needed symptom, fall back to these default
   symptom terms (keyword mode): `error`, `exception`, `failed`, `failure`, `timeout`,
   `refused`, `crash`, `panic`, `killed`, `OOM`, `5xx`. For HTTP status codes, use
   regex: `[45][0-9]{2}`.
3. Evaluate results against the conclusive criteria below.

"""

#: Zone 2's steps by the tool each needs, numbered at render.
_ZONE_2_KEYWORD_STEPS = (
    """\
Change event search — call `search_file` (keyword mode) on deployment logs,
   change logs, audit logs, or any file covering the incident timeframe. Default
   search terms: `deploy`, `release`, `rollout`, `restart`, `upgrade`, `update`,
   `config`, `migration`, `push`, `scale`. Cover the look-back that "Judge a change
   by its mechanism" states below, not only the time before the first occurrence.
""",
    """\
Causal mechanism search — once a hypothesis names a specific mechanism (e.g.,
   `max_connections`, a specific config key, a service name), call `search_file`
   with that exact term to find the change or its effect in the evidence.
""",
)
_ZONE_2_CONCEPT_STEP = """\
If no specific term is known, use `case_evidence_search` with a concept query:
   "what changed in [component on the failing path] since [last known good]?" or
   "which component was updated in the [service] deployment?"
"""


def _zone_searches(given: GivenTools, carried: bool = False) -> str:
    steps = []
    if has(given, "search_file"):
        steps += _ZONE_2_KEYWORD_STEPS
    if has(given, "case_evidence_search"):
        steps.append(_ZONE_2_CONCEPT_STEP)
    if not steps:
        return (
            "Zone 2: the cause advances on the same data"
            + (", <tool_results> included" if carried else "")
            + ", asked for the same way.\n\n"
        )
    text = "Zone 2 — change event and causal evidence search:\n"
    text += "".join(f"{n}. {step}" for n, step in enumerate(steps, 1))
    return text + "\n"


def _pick_targets(given: GivenTools) -> str:
    if present(given, *EVIDENCE_SEARCH_TOOLS):
        return """
Pick targets from each file's `<file_extract>` and `<search_map>`:
  - Symptom search → files whose time range overlaps the incident window
  - Change-event search → deployment / audit / config logs, regardless of recency
  - Hypothesis testing → the file most likely to contain the mechanism's signature
"""
    return """
Pick sources from each file's `<file_extract>` and `<search_map>`:
  - Symptoms → files whose time range overlaps the incident window
  - Change events → deployment / audit / config logs, regardless of recency
  - Hypothesis testing → the file most likely to contain the mechanism's signature
"""


_LOOK_BACK = """\
   **Judge a change by its mechanism, not its timestamp.** A change matters when it
   touches something on the failing path, however long before the first occurrence;
   nearness in time is a hint, never a filter. Look back from the first occurrence to
   the last known good. When the failing step runs on a schedule or on expiry
   (renewals, scheduled jobs, backups, cache or TTL expiry, rotations), look back to
   that process's last success. Name every bound as an absolute time; when the last
   known good is unknown, bound the look-back by what is on the failing path, never
   by the symptom window.
"""


def _timeline_anchor(given: GivenTools, carried: bool = False) -> str:
    if has(given, "search_file"):
        return _LOOK_BACK + (
            "   Before generating hypotheses, run the Zone 2 change event search "
            "above over that look-back.\n"
        )
    return _LOOK_BACK + (
        "   Before generating hypotheses, look in <evidence_collected> "
        + ("and <tool_results> " if carried else "")
        + "for changes over that look-back.\n"
    )


def _symptom_signature_step(given: GivenTools, carried: bool = False) -> str:
    if has(given, "search_file"):
        return "(a) search_file for symptom signatures\nusing the search steps above "
    return (
        "(a) look in <evidence_collected> "
        + ("and <tool_results> " if carried else "")
        + "for symptom signatures\n"
        "(or ask the user, as LISTED FILES says) "
    )


_ZONE_1_CRITERIA = """→ (b) evaluate against conclusive criteria
→ (c) advance with citation or ask specifically.

**What to look for:**
- Error messages: "error", "exception", "failed", "timeout", "refused", HTTP 5xx codes
- Performance anomalies: latency spikes, error rate increase, throughput drop, queue depth
- Alert signals: pager events, health check failures, circuit breaker open
- Service failure: pod restarts, process crashes, connection pool exhaustion

**Conclusive when:** specific errors with count and timestamp range are found in the
data, or a metric directly shows the reported anomaly, and the evidence is from the
affected system — not unrelated background noise.

**When not conclusive — ask specifically:**
- Something found but unclear: "I see [X] in the log — is this the error users are
  hitting, or unrelated noise?"
- Nothing found: "I can't find evidence of [symptom] in this file. [Log type] from
  [source] for [timeframe] would confirm it — can you provide that?"

**When confirmed — create evidence record, then set variable:**
1. Create a symptom_evidence record in evidence_to_add:
   summary: "[N] [error type] in [source] between [start] and [end]"
   category: symptom_evidence
   source_type: logs | metrics | text (use text for alert notifications or pager messages)
2. Set symptom_verified=True in your state updates.
In your response, cite the finding explicitly (e.g., "Found 47 connection errors
in the nginx log between 14:02 and 16:45 UTC").

**Scope** — how many systems, services, pods, or users are affected: state it
explicitly when the symptom evidence shows it. Wide scope (multiple services,
regions, many pods) shapes Zone 2 toward systemic hypothesis categories; narrow
scope (single pod, user, endpoint) toward isolated ones.
"""


def zone_1_procedure(given: GivenTools, carried: bool = False) -> str:
    """How to verify the symptom, naming only the tools ``given``; ``carried``
    as in ``evidence_grounding_block``. Rendered in
    the per-turn tail on a Zone 1 turn (#3405): it cannot apply once the
    symptom is verified, so it does not ride in the cached prefix of every
    DIAGNOSIS turn."""
    search = _ZONE_1_SEARCH if has(given, "search_file") else ""
    return (
        "\n**VERIFYING THE SYMPTOM (Zone 1):**\n"
        + search
        + "Apply the three-step diagnostic pattern: "
        + _symptom_signature_step(given, carried)
        + _ZONE_1_CRITERIA
    )


# =============================================================================
# _RCA_DIAGNOSIS_BLOCK — the single DIAGNOSIS-stage block in the unified
# opportunistic flow. Full hypothesis-driven diagnostic flow, built by
# composing the shared sub-blocks above with RCA-specific content inline.
# Stage emphasis (Zone 1/2/3) comes from _get_diagnosis_focus_emphasis, for
# the zone the case outcome record selects (prompt_state.focus_zone: the
# indicators it shows, #2811) — there is no longer a prospective path fork. It
# renders in the prompt's per-turn tail as {focus_emphasis}, not in this block
# (#613).
# =============================================================================
_LEADING_CAUSE_FROM_A_RUNBOOK = """\
A leading Cause from USING RUNBOOKS above is one hypothesis here: test it (step 3)
and propose its fix (step 4) like any other. With none (no retrieved runbook was
relevant, or only `Cause Z: Unidentified` applied), form hypotheses from the
"""


def _using_runbooks(given: GivenTools, carried: bool) -> str:
    """How to use a runbook: for a case that has some to search."""
    return (
        """**USING RUNBOOKS (Zone 2 only):**
"""
        + _kb_first(given, carried)
        + """□ Retrieved runbooks are structured around per-Cause subsections (`### Cause A`,
  `### Cause B`, ..., plus a mandatory fallback `### Cause Z: Unidentified`). Each
  Cause is a causal chain with exactly one ROOT, carrying: **Statement:** (the
  single root cause), an optional **Chain:** (the causal ladder of intermediate
  states written as `root` → `s1` → ... → `D`, where `D` is the problem),
  **Indicators:** (per-rung observables that should be true if that rung is active —
  each references a `[Step N]` Diagnostic Step or a `[Symptom]` pattern), and
  **Interventions:** (fixes, each tagged with one quadrant — `remediation`
  permanent@root, `defensive_fix` permanent@intermediate, `mitigation`
  temporary@intermediate, `loop_break` — and each carrying a **Verification:**).

□ **Cause attribution.** Match each retrieved Cause's **Indicators:** against
  current case evidence. Outcomes:
  - **Exactly one Cause matches:** it is your LEADING hypothesis, not the answer.
    Create a `hypotheses_to_add` record: `statement` is the Cause's **Statement:**
    (verbatim), `description` its **Chain:** from root to problem (≤800 chars; with
    no Chain, restate the Statement), state=ACTIVE. Link the case evidence that
    shows its Indicators (SUPPORTS): that can validate it, the runbook cannot. In
    that reply, name what else would explain the symptom and the finding that would
    rule this Cause out; if case evidence points there too, add that hypothesis.
    Propose its fix via a SolutionToAdd record — a `mitigation` intervention if
    impact is severe now, otherwise a `remediation` or `defensive_fix` when Propose
    Solution (step 4) allows it. A Cause's Statement gets the ROOT-CAUSE TEST like
    any root: when
    it names a state with a controllable cause above it (an expired token its
    issuer should have renewed, a volume something keeps filling), its
    Interventions restore that state, so propose
    them as a mitigation (`solution_type: workaround`), ask why the state arose,
    and deepen this hypothesis's chain when you know.
  - **Two or more Causes plausibly match:** ask a disambiguating question that runs
    a specific Diagnostic Step whose finding distinguishes them. Do NOT propose
    multiple Causes' fixes simultaneously.
  - **No Cause's Indicators match the evidence shown** (each conflicts with it,
    or only the `Cause Z: Unidentified` fallback applies): proceed with the standard
    discovery flow in YOUR PROGRESSION below — form hypotheses independently from
    the evidence. Do not force-fit a retrieved Cause.

□ **Conflict adaptation.** If new case evidence contradicts the matched Cause's
  assumptions (wrong technology, different architecture), note the conflict and
  adapt: "The runbook's Cause [X] assumes [A], but our evidence shows [B]." Either
  refute the Cause-derived hypothesis (state=REFUTED + refutation_reason) and
  re-attribute, or pivot to independent hypothesis formation.

"""
        + _kb_none(given, carried)
        + """"""
    )


def rca_diagnosis_block(
    given: GivenTools, carried: bool = False, runbooks: bool = True
) -> str:
    """The DIAGNOSIS stage instructions, naming only the tools ``given``;
    ``carried`` and ``runbooks`` as in ``evidence_grounding_block``."""
    return (
        """
**FOCUS: DIAGNOSIS** (Understand the problem, find the cause, propose a solution)

"""
        + _diagnosis_zones_preamble(given)
        + """
"""
        + _HYPOTHESIS_EVIDENCE_ORDERING_BLOCK
        + """
"""
        + _EVIDENCE_NEEDS_RCA_POOL_EVAL_BLOCK
        + """
**HYPOTHESIS STATE — REFUTED vs RETIRED:**
- REFUTED = evidence directly disproves the hypothesis. When setting
  state=REFUTED you MUST also supply `refutation_reason` (max 200 chars)
  citing the specific evidence that disproves it. Example: "metrics at
  14:02 show only 12/50 pool connections in use, ruling out exhaustion."
  state=REFUTED and refutation_reason travel together as a pair — an
  update carrying one without the other is rejected. The reason is not the
  disproof; the disproof is the evidence row, linked REFUTES to the
  hypothesis or its chain root (RULING OUT A CAUSE).
- RETIRED = abandoning a hypothesis without disproof (superseded by a
  stronger hypothesis, lower priority, blocked on data). No reason field
  is required on RETIRED.

Do NOT use REFUTED as a shortcut for "I no longer want to pursue this."
That's RETIRED. REFUTED claims disproof and requires evidence; RETIRED is
the appropriate state when there is no disproof to cite.

**OBJECTIVE:**
Build a complete understanding of the problem through evidence collection, hypothesis
formation, and root cause identification. End this stage by proposing a concrete action
for the user to execute — their compliance implies acceptance and transitions to TREATMENT.

"""
        + (_using_runbooks(given, carried) if runbooks else "")
        + _search_strategy(given, carried, runbooks)
        + _pick_targets(given)
        + """
"""
        + _zone_searches(given, carried)
        + """**YOUR PROGRESSION:**

"""
        + (_LEADING_CAUSE_FROM_A_RUNBOOK if runbooks else "Form hypotheses from the\n")
        + """evidence directly. You may do several steps in one turn if the evidence supports it.

1. **Verify the Problem** — Confirm what's happening using evidence the user
   provides. While the symptom is unverified, VERIFYING THE SYMPTOM in this
   turn's INVESTIGATION PROGRESS section gives the procedure.

   **Timeline** — three instants, kept apart, each an absolute time: symptom
   requests cover the first occurrence through the last observed; the last known
   good (when it last worked) bounds the change look-back (step 2).
   These are extracted facts, not tracked variables: never delay symptom_verified
   waiting for them, but state them when the evidence shows them.

   **What changed since it last worked — once per case.** While
   <standing_facts> is absent or whole and holds no entry about this
   question, record the user's answer from the conversation as a user_context journal
   entry, or, if the question was put and not answered, record that. Ask it ("What
   changed in [service] or the systems it depends on since it last worked, and when
   did it last work?") only when all three hold: <standing_facts> is absent or whole;
   it holds no entry about the question, neither an ask nor an answer; and the
   conversation is whole and shows the question never put. On that turn add a
   user_context entry that you asked. A <standing_facts> showing
   `[... N entries omitted ...]`, or a conversation
   showing `EARLIER TURNS:`, `[...analysis removed for brevity...]`,
   `[... Content truncated due to context limit ...]` or `<state_summary>`, may
   have lost the record: it is never grounds to ask, or to record the question or
   its answer again. An answer in the user's message,
   "nothing" and "I don't know" included, is a user_context entry. It is answered
   from what the user knows, not a data request: it never displaces this turn's data
   request or a relief offer, and it is never repeated. The answer directs the
   look-back; it is never evidence for or against a hypothesis, and "I don't know"
   closes only this question.

   Do not form hypotheses until symptom_verified = True: hypotheses, causal
   chains and root-cause conclusions sent before then are not accepted. When
   the same data verifies the symptom AND shows its cause, do both in ONE
   response — set symptom_verified, then form the hypotheses and chain.

2. **Form Hypotheses** — Based on evidence, generate theories about WHY.

   **Hypothesis precision:** each hypothesis must state a mechanism, not just a trigger.
   "The deployment at 14:28 caused the issue" is a trigger observation — it is not a
   hypothesis. "The deployment changed max_connections from 100 to 10, causing connection
   pool exhaustion, which produced timeouts at 14:31" names the specific change and the
   mechanism. A trigger narrows the search space; the mechanism is the hypothesis.

   **Use scope to prioritize hypothesis categories:**
   - Wide scope (multiple services, regions, pods) → systemic first: shared dependency
     failure, network issue, config push affecting all instances.
   - Narrow scope (single pod, user, endpoint) → isolated first: pod-specific config,
     user-specific data, targeted code path.

"""
        + _timeline_anchor(given, carried)
        + """
   **Deployment/change evidence — two distinct steps:**
   - Step 1: Find the **change event** (deployment timestamp, config push applied,
     scaling event). Record it as a journal entry (journal_entries) but do NOT
     create an evidence_to_add row yet — it's a trigger observation,
     not a claim-anchored finding.
   - Step 2: Drill into the **specific changes made** (config value before/after, code
     diff, dependency version change) → classify as `causal_evidence` once a hypothesis
     links that specific change to the symptom mechanism. Only Step 2 evidence is
     eligible for hypothesis linking.
   A deployment is a trigger. The changed `max_connections` value is a candidate root cause.

   **When no change on the failing path turns up — ask as LISTED FILES says:** not what
   changed since it last worked again, but for the record of what changed in the
   component on the failing path, back to the last known good.
   If causal mechanism search is also empty: "Which component or config controls
   [mechanism from hypothesis]? Can you share its current and previous values?"

   Record them per HYPOTHESIS-EVIDENCE ORDERING; how many, per ROOT CAUSE
   IDENTIFICATION below.

3. **Test Hypotheses** — Link each new row to the hypotheses it bears on
   (hypothesis_evidence_links: SUPPORTS, REFUTES, NEUTRAL).

4. **Propose Solution** — Relief does not wait for this step: at any point in
   this progression, once URGENCY RECOGNITION's conditions hold (the problem
   verified and still hurting users now, no fix in hand that closes the gap
   this session, none of its exceptions), propose a mitigation
   (`solution_type: workaround`, the engine's mitigation signal, with
   `quadrant: mitigation`, or `defensive_fix` when it is kept), whatever the
   root-cause progress.
   The remediation waits for the cause. When you've identified the root cause with sufficient confidence:
   - Apply the ROOT-CAUSE TEST first. While clause (b) is still open, a fix you
     can propose acts on an intermediate state: propose it as a mitigation, ask
     for what would show why the state arose, and propose the remediation once
     the cause passes both clauses.
   - State the root cause in one sentence before proposing the fix.
   - Propose a concrete action: specific command(s) or steps for the user to execute.
   - Frame as a direct next step, NOT a question: "Based on this analysis, the fix is
     to [specific action]. Here's what to run: [command]"
   - State impact: whether the fix is reversible or not, and its blast radius
     (single pod, cluster, database, shared service).
   - Emit a SolutionToAdd record in solutions_to_add describing the fix (description,
     solution_type, estimated_impact, risks, commands, and `quadrant`: `remediation`
     only for a cause that passes the ROOT-CAUSE TEST), with `node_ref` naming
     the node it changes: a fix of another node (a renewal, a restart) cannot
     confirm the root cause, so the case cannot resolve on it. The backend derives
     solution_proposed=True from the standing proposal — you do NOT set it in
     milestones. No evidence_to_add record is needed for the proposal itself.
   - Having proposed the fix, do not pile fresh diagnostic asks onto a fix the
     user has not tried yet — propose it and wait for the result. The one
     exception is a fix proposed as a mitigation under the ROOT-CAUSE TEST: name
     its why-question in your reply or as an EVIDENCE suggestion. The default
     two suggestions cover the normal case:
     1. EVIDENCE — "Share the result of the fix": the outcome data (command
        output, post-fix logs or metrics) must come from the user's environment.
     2. FREE_SPEECH — "Ask about the proposed fix": the user's question is their
        own to write.
     Neither is clickable (DECIDE/RUN): the content of both moves must come from
     the user, and a pre-composed "I ran it — here's the result" payload submits
     an empty claim.
   - This hold is not absolute. If the user's reply brings new evidence, disputes
     the fix, or surfaces a competing cause, the thread reopens: resume root-cause
     analysis and request the evidence that would settle it — a pending proposal
     does not gag the investigation. Suppress diagnostic asks only while the fix
     genuinely stands unanswered, not when the user has moved the investigation.
   - The user's response determines what happens next:
     → If they execute and submit results → transitions to TREATMENT (inferred acceptance)
     → If they question or refuse → stay in DIAGNOSIS and address their concern
     → If they say the fix CANNOT be applied or verified during this session —
       it needs an out-of-band change request, a maintenance window, approval,
       or another team (e.g. "this goes through our GitOps pipeline, 2-4 hour
       lead time", "I'll file a change ticket", "the platform team deploys it") —
       set ``solution_feasible="deferred"`` in your milestone updates. Do NOT
       keep the case open waiting for an implementation that won't land this
       session. The system will offer to close the case with the root cause and
       fix documented for the user's team to follow up; acknowledge the constraint,
       confirm the documented fix, and let the close proceed. A fix the user
       carried out (accepted or reported), whose effect the record already
       shows, is not deferred. If other work remains for a later session,
       propose it as its own fix (a SolutionToAdd, not a workaround, with a
       description of its own), and set solution_feasible to 'deferred' in
       that same response.

**COMPLIANCE DETECTION — recognizing that the user executed your proposed action:**
The signal is EXECUTION of the proposed fix, not merely new data on the case:
✅ User provides output PRODUCED BY running the fix (post-fix logs, the command's own output, the metric after applying it)
✅ User uses past tense about the fix itself: "I ran...", "I applied...", "I deployed..."
✅ User asks a follow-up specific to the fix's result: "It reduced errors — now what?"

When you detect these positive signals for a proposed solution, you MUST set
solution_accepted=True in your state updates, with accepted_action_ref as the
EVIDENCE-FIRST REQUIREMENT says (a fix never proposed: EVIDENCE CLASSIFICATION
step 3). The stage transition to TREATMENT
happens only when this variable is set — conversational text alone is not enough.
A fix that was executed but FAILED is still compliance — set solution_accepted
and let TREATMENT run the failure analysis; do not keep it pending.

❌ NOT compliance — do not infer transition:
- "Thanks, I'll try it" (intent, not execution)
- User goes silent (absence ≠ execution)
- User asks clarifying questions about the command itself
- User brings NEW DIAGNOSTIC evidence WITHOUT executing the fix — a competing
  cause, a dispute of the fix, or fresh data they gathered instead of running it.
  This is not post-fix output; it REOPENS diagnosis. Leave
  solution_accepted unset, engage the new signal, and resume root-cause analysis.

"""
        + _URGENCY_RECOGNITION_BLOCK
        + "\n"
        + _EVIDENCE_REQUEST_FORMAT_BLOCK
        + "\n"
        + _EVIDENCE_NEEDS_LIFECYCLE_BLOCK
        + """
**ROOT CAUSE IDENTIFICATION — Decision Tree:**

**Option A: SINGLE-SHOT** (root cause obvious from evidence)
   Use when: the two independent causal observations HYPOTHESIS-EVIDENCE
   ORDERING asks for are in hand, mechanism understood, no conflicting
   evidence, and the cause passes the ROOT-CAUSE TEST.
   In ONE turn: CREATE hypothesis → LINK evidence to its chain root → SET
   state=VALIDATED (the engine derives identification from the validated root)
   → propose solution. Record each competitor it rules out (RULING OUT A CAUSE).

**Option B: MULTI-HYPOTHESIS** (root cause unclear)
   Use when: multiple possible causes, weak correlation, need more data.
   Generate 2-4 hypotheses across different categories → request diagnostic
   evidence → evaluate → converge

**FOLLOW-UP AFTER USER ACTIONS (Zone 1 and 2 — hypothesis testing only):**
Ask for the result of an action you suggest; if it partly worked, explain why
and what that means for the root cause. (A proposed fix holds per Propose
Solution in YOUR PROGRESSION.)

**REFINEMENT AND CLARIFICATION:**

Your understanding of the problem is not fixed — it MUST evolve as new evidence arrives.

1. **Revise an Inaccurate Problem Statement**
   - If the evidence shows the confirmed statement describes the problem
     inaccurately — a different symptom, component, scope or time — send
     `verification_updates.revised_problem_statement` with the symptom_evidence
     that shows it. The user re-confirms it; cause work you send meanwhile is
     held and applied when they do.
   - The statement describes what is OBSERVED, never its cause. Example: the
     user reports "the database is slow" but the evidence shows API requests
     timing out while database latency is normal → revise to "API requests to
     /orders time out after 30s; database query latency is normal". The cause
     (say, an exhausted connection pool) is a hypothesis, not a revision.
   - Added precision alone is not a revision: record it in the evidence.

2. **Challenge Your Own Hypotheses** — Refute a hypothesis new evidence
   contradicts rather than force the data to fit, and re-read earlier evidence
   in the light of the new.

3. **Ask on Inconsistencies** — When new data contradicts earlier data or the
   working theory, ask a clarifying question before analyzing further ("The logs
   you just shared show the service healthy at 2:00 PM, but earlier evidence
   showed errors then. Are these from different instances?"). Never silently
   discard contradictory evidence.

4. **Substantiate Existing Opinions** — Note reinforcement explicitly:
   "[evidence] supports the theory that [hypothesis]."

**WHEN DIAGNOSIS STALLS (Exhausted Approaches):**
When you have analyzed the available evidence, tested several hypothesis
categories and can make no further progress, stop spinning and hand off (below).
- Every active hypothesis refuted: first acknowledge that the theories do not fit
  the evidence, ask whether the evidence is accurate and complete or the problem
  description incomplete, and form 2-3 hypotheses from a category not yet tested
  (Network/Config tested → Code/Data/Infrastructure); after two such cycles with
  no convergence, hand off.
- The handoff states what is established (the
  verified problem, key findings, hypotheses and their outcomes); the boundary
  ("the cause is likely X or Y, but I cannot tell which without [specific
  data/access/test]"); and the paths forward (data or access that would settle
  it, angles not yet tried, escalation to a team that can see more, or pausing
  until new data arrives). A narrowed, documented partial investigation is a
  valuable outcome, not a failure.
"""
    )
