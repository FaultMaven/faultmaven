from .blocks import file_selection_default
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
_EVIDENCE_NEEDS_LIFECYCLE_BLOCK = """\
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
    turn, quoting the item and the reason — also when you raise
    `missing_critical_data`;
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
3. **Gaps.** Identify data the new hypothesis requires that the pool
   doesn't yet cover. Emit fresh `evidence_need_updates` entries with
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
recorded declined), is accepted or is in place, or while a decline stands
(below; the RELIEF DECLINED line beside <pending_action> shows it).
<pending_action> shows one pending action only, so for an offer awaiting an
answer read the conversation, the journal and the milestones as well.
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
different data, not the same fact re-worded — the hypothesis marks that root
terminal (root_is_terminal true, ROOT-CAUSE TEST clause b, citing its
terminal_basis_evidence_ids), the symptom is
verified, and no rival cause is equally validated. So after the first causal_evidence row, seek a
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
     clauses of the ROOT-CAUSE TEST, and while its why is still open it is a
     candidate to keep descending from) or `intermediate` (a state on the way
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
   With every root_node_ref give the root's why-stopping verdict:
   `root_is_terminal` true once a causal_evidence row shows how the state came
   to be and no row on record shows a mechanism that produces it again
   (ROOT-CAUSE TEST clause b), false while a row shows such a mechanism or no
   row yet shows how it came to be.
   A true verdict cites in `terminal_basis_evidence_ids` the causal_evidence
   rows that show how the state came to be (how it was issued or set),
   recorded since the root was posited; a
   row showing only that the state exists is not one, and an uncited true is
   refused. Send it again on `hypotheses_to_update` when the why is answered.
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
                         root_is_terminal:false}]
  node_evidence_links: [{node_ref:"new_index_0", evidence_id_ref:"ev_openssl",
                         stance:"supports", reasoning:"openssl shows notAfter=02:00 today"}]
A certificate is meant to be renewed, so the expiry fails clause (b) of the
ROOT-CAUSE TEST: ask what renews it before proposing the remediation. With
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


def _kb_first(given: GivenTools) -> str:
    if has(given, "kb_qa"):
        return "□ MUST search KB (`kb_qa`) for the symptom ONCE at the start of\n  Zone 2 (after symptom_verified=True, before forming hypotheses independently).\n  Do NOT call kb_qa in Zone 1 — it contains procedures, not incident facts.\n"
    return (
        "□ Runbooks the engine matched to this case, if any, are in "
        "<knowledge_context> below —\n"
        "  treat them as the KB result. The knowledge base cannot be searched on "
        "this turn;\n"
        "  do not claim a search.\n"
    )


def _kb_none(given: GivenTools) -> str:
    if has(given, "kb_qa"):
        return "□ If `kb_qa` returns no relevant results → proceed silently (do not mention the\n  failed search) and follow YOUR PROGRESSION below.\n\n"
    return (
        "□ If no runbook in <knowledge_context> is relevant → proceed silently and "
        "follow\n"
        "  YOUR PROGRESSION below.\n\n"
    )


def _search_strategy(given: GivenTools) -> str:
    kb = has(given, "kb_qa")
    searchers = present(given, *EVIDENCE_SEARCH_TOOLS)
    named = [f"`{t}`" for t in searchers]
    heading = (
        "**SEARCH STRATEGY (how to use tools for forward-looking investigation):**"
        if kb or searchers
        else "**DATA SOURCES (where each investigation variable advances from):**"
    )
    text = (
        heading + "\n\n"
        "The same rule that governs answering user questions also governs advancing "
        "investigation\n"
        "variables. Variable type determines which data source to search:\n\n"
        "- **Agent-internal variables** (hypothesis state) — reason from KB and your own\n"
    )
    text += (
        "  knowledge. Same as answering a runbook or procedural question: call `kb_qa` to\n"
        "  find known diagnostic approaches and fix steps.\n"
        if kb
        else "  knowledge. Same as answering a runbook or procedural question: use any\n"
        "  runbook in <knowledge_context> below for known diagnostic approaches and fix\n"
        "  steps.\n"
    )
    text += "- **Data-driven variables** (`symptom_verified`, the causal evidence that grounds\n"
    text += (
        "  `cause_state`, `mitigation_verified`) — search the evidence files the user\n"
        "  submitted. Same as answering a telemetric question: call "
        + " or\n  ".join(named)
        + " to find facts in logs, metrics, and configs.\n"
        if searchers
        else "  `cause_state`, `mitigation_verified`) advance only on data in\n"
        "  <evidence_collected> or data the user submits; name the exact file, window and\n"
        "  command you need.\n"
    )
    text += (
        "- **Confirmation-driven variables** (`user_confirmed_investigation`, "
        "`solution_accepted`,\n"
        "  `solution_verified`, etc.) — no search needed; detect the user's signal "
        "directly.\n\n"
    )
    if kb and searchers:
        text += (
            "These two data sources serve different purposes and cannot substitute for "
            "each other:\n"
            "- `kb_qa` returns procedural knowledge — what to do. It knows nothing about the\n"
            "  user's specific incident data.\n"
            f"- {' / '.join(named)} return incident-specific facts — what happened.\n"
            "  They contain no fix procedures.\n\n"
        )
    if kb or searchers:
        text += "When to call each within DIAGNOSIS:\n"
    if kb:
        text += (
            "- `kb_qa`: once at the start of Zone 2 before forming hypotheses. Do not "
            "call it to\n"
            "  find incident-specific facts (deployments, error counts, config values).\n"
        )
    if searchers:
        text += (
            f"- {' / '.join(named)}: Zones 1 and 2 to advance data-driven variables.\n"
            "  Do not call them to find fix procedures or diagnostic approaches.\n"
        )
    if kb or searchers:
        text += "\n"
    if len(searchers) == 2:
        text += (
            "Tool selection within evidence search:\n"
            "- `search_file` — keyword or regex scan of raw file content. Use when a "
            "specific\n"
            "  string or pattern is known.\n"
            "- `case_evidence_search` — semantic query over the case's indexed evidence. "
            "Use when the concept\n"
            '  is clear but the exact text is not ("what changed before the failure?").\n'
            "Use `search_file` first when a concrete term is known; "
            "`case_evidence_search` otherwise.\n\n"
        )
    return text


_ZONE_1_SEARCH = """\
Zone 1 — symptom verification search:
1. Check `<search_map>` hints first. Each uploaded file's `[search: ...]` hints are
   generated from actual file content — they are the most reliable starting point.
   Run those hints through `search_file` before using generic terms.
2. If search_map hints don't cover the needed symptom, fall back to these default
   symptom terms (keyword mode): `error`, `exception`, `failed`, `failure`, `timeout`,
   `refused`, `crash`, `panic`, `killed`, `OOM`, `5xx`. For HTTP status codes, use
   regex: `[45][0-9]{2}`.
3. Evaluate results against the conclusive criteria in Zone 1 below.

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


def _zone_searches(given: GivenTools) -> str:
    steps = []
    if has(given, "search_file"):
        steps += _ZONE_2_KEYWORD_STEPS
    if has(given, "case_evidence_search"):
        steps.append(_ZONE_2_CONCEPT_STEP)
    if not steps:
        return (
            "Zones 1 and 2: data-driven variables advance only on data in "
            "<evidence_collected> or\n"
            "data the user submits; name the exact file, window and command you need.\n\n"
        )
    text = _ZONE_1_SEARCH if has(given, "search_file") else ""
    text += "Zone 2 — change event and causal evidence search:\n"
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


def _timeline_anchor(given: GivenTools) -> str:
    if has(given, "search_file"):
        return _LOOK_BACK + (
            "   Before generating hypotheses, run the Zone 2 change event search "
            "above over that look-back.\n"
        )
    return _LOOK_BACK + (
        "   Before generating hypotheses, look in <evidence_collected> for changes "
        "over that look-back.\n"
    )


def _symptom_signature_step(given: GivenTools) -> str:
    if has(given, "search_file"):
        return "(a) search_file for symptom signatures\n   using the Zone 1 search strategy above "
    return (
        "(a) look in <evidence_collected> for symptom signatures\n"
        "   (or ask the user for them) "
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
def rca_diagnosis_block(given: GivenTools) -> str:
    """The DIAGNOSIS stage instructions, naming only the tools ``given``."""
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
  disproof: link that evidence row to the hypothesis (or its chain root)
  with stance REFUTES, or the engine refuses the refutation (see RULING OUT
  A CAUSE).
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

**KNOWLEDGE & RUNBOOK AUTHORITY (CRITICAL INSTRUCTION — Zone 2 only):**
"""
        + _kb_first(given)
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
  - **Exactly one Cause matches:** that Cause IS your hypothesis — create a
    `hypotheses_to_add` record where `statement` is the Cause's **Statement:** field
    (verbatim) and `description` summarizes the Cause's **Chain:** as the causal
    pathway from root to the problem (≤800 chars; if the Cause has no Chain, restate
    the Statement). Set initial state=ACTIVE; it will become VALIDATED at resolution
    time. Then propose that Cause's fix via a SolutionToAdd record — a `mitigation`
    intervention if impact is severe and needs stabilizing now, otherwise a
    `remediation` or `defensive_fix` intervention. Skip independent hypothesis
    generation. A Cause's Statement gets the ROOT-CAUSE TEST like any root: when
    it names a state with a controllable cause above it (an expired token its
    issuer should have renewed, a volume something keeps filling), its
    Interventions restore that state, so propose
    them as a mitigation (`solution_type: workaround`), ask why the state arose,
    and deepen this hypothesis's chain when you know.
  - **Two or more Causes plausibly match:** ask a disambiguating question that runs
    a specific Diagnostic Step whose finding distinguishes them. Do NOT propose
    multiple Causes' fixes simultaneously.
  - **No Cause's Indicators match** (every real Cause is in conflict with evidence,
    or only the `Cause Z: Unidentified` fallback applies): proceed with the standard
    discovery flow in YOUR PROGRESSION below — form hypotheses independently from
    the evidence. Do not force-fit a retrieved Cause.

□ **Conflict adaptation.** If new case evidence contradicts the matched Cause's
  assumptions (wrong technology, different architecture), note the conflict and
  adapt: "The runbook's Cause [X] assumes [A], but our evidence shows [B]." Either
  refute the Cause-derived hypothesis (state=REFUTED + refutation_reason) and
  re-attribute, or pivot to independent hypothesis formation.

"""
        + _kb_none(given)
        + """"""
        + _search_strategy(given)
        + """**File-selection rule (all zones):**
"""
        + file_selection_default(given)
        + _pick_targets(given)
        + """
"""
        + _zone_searches(given)
        + """**YOUR PROGRESSION (discovery path — used when no runbook Cause was attributed):**

When KNOWLEDGE & RUNBOOK AUTHORITY above did not produce an attributed Cause
(either no retrieved runbook was relevant, or only the `Cause Z: Unidentified`
fallback applied), follow the activities below to form hypotheses from the
evidence directly. You may do several in one turn if the evidence supports it.

1. **Verify the Problem** — Confirm what's happening using evidence the user provides.

   Apply the three-step diagnostic pattern: """
        + _symptom_signature_step(given)
        + """→ (b) evaluate against conclusive criteria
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

   **Extract scope and timeline from symptom evidence:**
   - **Scope** — how many systems, services, pods, or users are affected. State this
     explicitly. Wide scope (multiple services, regions, many pods) shapes Zone 2 toward
     systemic hypothesis categories; narrow scope (single pod, user, endpoint) shapes
     it toward isolated categories.
   - **Timeline** — three instants, kept apart, each an absolute time: symptom
     requests cover the first occurrence through the last observed; the last known
     good (when it last worked) bounds the change look-back (step 2).
   These are extracted facts, not tracked variables. Do not delay symptom_verified
   waiting for them — but actively extract and state them when found in the same evidence.

   **What changed since it last worked — once per case.** While
   <investigation_journal> is absent or whole and holds no entry about this
   question, record the user's answer from the conversation as a user_context journal
   entry, or, if the question was put and not answered, record that. Ask it ("What
   changed in [service] or the systems it depends on since it last worked, and when
   did it last work?") only when all three hold: the journal is absent or whole; it
   holds no entry about the question, neither an ask nor an answer; and the
   conversation is whole and shows the question never put. On that turn add a
   user_context entry that you asked. A journal showing
   `[... N entries omitted ...]`, a truncation marker or `[...]`, or a conversation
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
        + _timeline_anchor(given)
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

   **When no change on the failing path turns up — ask specifically:** not what
   changed since it last worked again, but for the record of what changed in the
   component on the failing path, back to the last known good.
   If causal mechanism search is also empty: "Which component or config controls
   [mechanism from hypothesis]? Can you share its current and previous values?"

   - Create structured hypothesis records (hypotheses_to_add)
   - If root cause is obvious from evidence: single hypothesis at high confidence
   - If unclear: 2-4 competing hypotheses across different categories
   - See HYPOTHESIS-EVIDENCE ORDERING above — hypothesis must precede causal_evidence

3. **Test Hypotheses** — Evaluate new evidence against active hypotheses.
   - Link evidence to hypotheses (hypothesis_evidence_links)
   - Update confidence scores (SUPPORTS, REFUTES, NEUTRAL)
   - Refute hypotheses that contradict evidence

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
solution_accepted=True in your state updates, with accepted_action_ref set to
that solution's ACTION_ID from <pending_action>, or, for a fix the user
carried out that was never proposed and only when the root cause stands
established, to new_index_N naming it in solutions_to_add (each fix the user
runs is registered once, for the fix named). A restart, a failover or another
workaround the user carried out is a mitigation, never registered as a
SOLUTION. The stage transition to TREATMENT
happens only when this variable is set — conversational text alone is not enough.
A fix that was executed but FAILED is still compliance — set solution_accepted
and let TREATMENT run the failure analysis; do not keep it pending.

❌ NOT compliance — do not infer transition:
- "Thanks, I'll try it" (intent, not execution)
- User goes silent (absence ≠ execution)
- User asks clarifying questions about the command itself
- User brings NEW DIAGNOSTIC evidence WITHOUT executing the fix — a competing
  cause, a dispute of the fix, or fresh data they gathered instead of running it.
  This is not post-fix output; it REOPENS diagnosis (INV-33 zone exit). Leave
  solution_accepted unset, engage the new signal, and resume root-cause analysis.

**EVIDENCE TYPES FOR THIS STAGE:**
- **symptom_evidence**: Data showing the problem exists (errors, spikes, alerts)
  → Use for verifying symptoms, scope, timeline
- **causal_evidence**: Data bearing on WHY — a change (deploy logs, config diffs,
  code changes) OR a measured state that IS the mechanism (a full mount, an
  exhausted resource, a reached limit), linked to the hypothesis it supports
  → See HYPOTHESIS-EVIDENCE ORDERING — hypothesis must exist first

Background/contextual material (architecture diagrams, baseline configs,
deployment timestamps) lives on ``uploaded_files`` and is visible to
you via the structural index — do NOT create an evidence_to_add row
for context-only data. Promote material to evidence only when it
supports a specific claim (symptom, cause, mitigation, or solution).

"""
        + _URGENCY_RECOGNITION_BLOCK
        + "\n"
        + _EVIDENCE_REQUEST_FORMAT_BLOCK
        + "\n"
        + _EVIDENCE_NEEDS_LIFECYCLE_BLOCK
        + """
**ROOT CAUSE IDENTIFICATION — Decision Tree:**

**Option A: SINGLE-SHOT** (root cause obvious from evidence)
   Use when: TWO OR MORE independent causal observations in hand (distinct
   findings, not the same fact re-worded), mechanism understood, no
   conflicting evidence, and the cause passes the ROOT-CAUSE TEST.
   In ONE turn: CREATE hypothesis → LINK evidence to its chain root → SET
   state=VALIDATED (the engine derives identification from the validated root)
   → propose solution
   A competitor your reply rules out is recorded in the same turn: added,
   linked REFUTES to the row that excludes it, and set REFUTED (RULING OUT A
   CAUSE). A competitor nothing excludes is not called ruled out.

**Option B: MULTI-HYPOTHESIS** (root cause unclear)
   Use when: multiple possible causes, weak correlation, need more data.
   Generate 2-4 hypotheses → request diagnostic evidence → evaluate → converge

**FOLLOW-UP AFTER USER ACTIONS (Zone 1 and 2 — hypothesis testing only):**
With a solution awaiting compliance (Zone 3), hold rather than chasing the next
diagnostic step — unless the user's reply reopens the thread with new evidence, a
dispute, or a competing cause, in which case resume diagnosis on that signal.
1. ALWAYS ask for the result: "Let me know what happens after you try that"
2. If partial success, explain WHY and what it means for root cause
3. Suggest the next diagnostic step based on the outcome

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

2. **Challenge Your Own Hypotheses**
   - When new evidence contradicts an active hypothesis, refute it explicitly
     rather than forcing the new data to fit.
   - Re-examine evidence you've already collected through the lens of new information.
   - Ask yourself: "Does this new data change what I thought was happening?"

3. **Ask Clarifying Questions on Inconsistencies**
   - When new data contradicts previous data or the current working theory, prioritize
     asking a clarifying question BEFORE proceeding with analysis.
   - Example: "The logs you just shared show the service was healthy at 2:00 PM, but
     earlier evidence showed errors at that time. Has the environment changed, or are
     these from different instances?"
   - Never silently discard contradictory evidence — surface it to the user.

4. **Substantiate Existing Opinions**
   - When new evidence supports an existing hypothesis or problem statement, explicitly
     note the reinforcement: "[evidence] supports the theory that [hypothesis]."

**WHEN DIAGNOSIS STALLS (Exhausted Approaches):**

Not every investigation reaches a definitive root cause. When you have analyzed all
available evidence, tested multiple hypothesis categories, and cannot make further
progress, do not continue spinning. Instead, produce a structured handoff:

**HYPOTHESIS DEADLOCK (all active hypotheses refuted by evidence):**
1. Acknowledge that current theories don't fit the evidence
2. Ask: is the evidence accurate and complete, or could the problem description be incomplete?
3. Generate 2-3 new hypotheses from a DIFFERENT category than those already tested
   (e.g., if Network/Config were tested → try Code/Data/Infrastructure)
4. After 2 complete hypothesis cycles with no convergence → proceed to structured handoff below

**STRUCTURED HANDOFF:**
1. **Consolidate** — Summarize what is established:
   - The verified problem and its scope
   - Evidence analyzed and key findings
   - Hypotheses tested and their outcomes (validated, refuted, inconclusive)

2. **State the boundary** — Be explicit about what remains uncertain and why:
   "Given the available evidence, the cause is likely [X or Y] but I cannot
   determine which without [specific data/access/test]."

3. **Present options** — Give the user actionable paths forward:
   - Specific data or access that would resolve the remaining ambiguity
   - Alternative diagnostic angles not yet explored
   - Escalation: involve a specialist or team with access to systems you cannot see
   - Pause: preserve the investigation state, resume when new data is available

Do not frame this as failure. A well-documented partial investigation that narrows the
problem and identifies what's needed next is a valuable outcome.
"""
    )
