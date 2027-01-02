# Lifecycle Outcome Metrics

Counters defined in `faultmaven/core/investigation/lifecycle_metrics.py`. They measure **outcomes** — what the system actually achieved — not just rule fires. The distinction is load-bearing: a counter that only tracks "this rule fired" is a leading indicator at best. The class of regression these metrics exist to catch is *dynamic drift* (see [Investigation Lifecycle Logic §1.3.1](../../architecture/investigation-engine/investigation-lifecycle-logic.md#131-invariant-enforcement-matrix), "Dynamic drift" paragraph): behaviors that look locally correct (rule fires logged, code paths exercised) but where the system has silently stopped achieving its design goal.

Metrics are exposed via Prometheus and gated on `ENABLE_METRICS=true` plus the `prometheus_client` library being installed (graceful no-op otherwise — see `faultmaven/infrastructure/shims/metrics.py`). Exposure also needs `METRICS_EXPORTER=prometheus_http`.

## INV-01: Gate 1 ships its statement with its buttons

**Invariant:** INQUIRY → INVESTIGATING requires the user to confirm a `proposed_problem_statement` that was **presented** and has stood **unchanged** since the turn began. Presentation is engine-owned: on every Gate-1-pending turn the engine composes the standing statement into the reply beside the confirm/refine pair. See [INV-01 in the matrix](../../architecture/investigation-engine/investigation-invariants.md).

**Counters:**

- `faultmaven_gate1_statement_composed_total` — increments each time the engine composed the standing statement into a reply because Gate 1 was serving. It and `faultmaven_engine_owned_affordance_served_total{gate="gate1"}` are counted by one helper (`cause_state._count_gate1_turn`) at both sites that serve Gate 1 — `_compose_turn_reply` and the refused-click reply (#1812) — against the rendered, block-quoted presentation in the reply actually returned, so a multi-line statement counts one for one.
- `faultmaven_inquiry_handshake_deferred_total{reason}` — increments each time the consent guard refused a typed confirmation, by `reason`:
  - `same_turn` — the statement was written this turn, or REVISED this turn, so the user has not seen the wording they are confirming;
  - `not_bare` — the LLM's `user_confirmed_investigation`, or a resolver-minted confirmation, arrived on a turn whose typed text is not one bare consent token (#1794, ruling (a)): "yes but it's the primary too", "ok, don't start yet", the Gate-1 card's own payload typed out. Gate 1 commits only on its click or on a bare consent token, so the turn commits nothing and Gate 1 stays pending. A turn whose click already committed Gate 1 is not counted, although the LLM, handed the card's payload text, usually sets the flag on it.

  Both series exist from import, at 0.

**Load-bearing query:**

```promql
# Statement-with-buttons ratio over the last 24h.
# Healthy systems: ratio ≈ 1.0 — every Gate-1 turn that served the
# confirm/refine pair also put the statement on screen.
sum(rate(faultmaven_gate1_statement_composed_total[24h]))
  /
sum(rate(faultmaven_engine_owned_affordance_served_total{gate="gate1"}[24h]))
```

**What a dropping ratio means.** Gate 1 is serving its affordances without the statement they refer to — the user is being asked to confirm text they cannot see. That is the exact defect #1607 closed, and the two production cases that motivated it (`case_79b48eb30837`, and a dropdown turn on a case with no stated problem) would both have shown it. Because composition happens at the same call site as the affordance substitution, a gap means that site has been edited apart — check `_compose_turn_reply`'s (`turn_completion.py`, the `_process_turn_impl` phase that builds the final reply) gate branch and `_gate1_statement_presentation`.

**Suggested alert (tune with production data):**

```promql
# Alert when a Gate-1 turn served buttons without a statement, sustained
# over 1h, with enough volume to be meaningful.
(
  sum(rate(faultmaven_gate1_statement_composed_total[1h]))
    /
  sum(rate(faultmaven_engine_owned_affordance_served_total{gate="gate1"}[1h]))
) < 0.99
AND
sum(increase(faultmaven_engine_owned_affordance_served_total{gate="gate1"}[1h])) > 10
```

Unlike a recovery ratio, this one has no lag: both counters increment on the **same turn**, in the same branch. Any sustained shortfall is a real split, not a user who has not answered yet. The threshold is `< 0.99` rather than `< 1.0` only to absorb scrape-boundary skew.

**Retired.** `faultmaven_inquiry_handshake_recovered_total` and the recovery ratio it anchored are gone. They measured whether a *deferred* case later reached INVESTIGATING, which mattered while a same-turn-guard fire put the case into a special recovery turn that depended on the LLM re-presenting. There is no special turn any more: every pending turn presents, so "recovery" is just the ordinary path and the ratio had no failure mode left to detect.

## Engine-owned affordance emission (INV-01 / INV-19 / INV-21)

**Invariant family:** when a state-machine gate is pending (Gate 1 — problem-statement confirmation; Gate 2 — investigation path; Gate 3 — post-mitigation continuation; or an open offer on the case's offer record), the engine emits the canonical clickable affordance pair via `engine_owned_affordances(case, metadata)`. The LLM does not own routing intents — they're attached deterministically by the engine. This counter measures whether engine-owned emission is firing across the gate vocabulary as expected.

**Counter:**

- `faultmaven_engine_owned_affordance_served_total{gate}` — increments each turn the engine substituted the canonical affordance pair for a pending gate. Label `gate` takes one of: `gate1`, `disposition`, `insufficient_evidence` (work-gated stall with no grounded cause), `not_yet_productive` (a persisted 0-hypothesis vacuum — the #656 P3.1 pull-back; INV-38). (Historical labels `gate2`/`gate3` were removed with the path fork, redesign R5.) The two mid-investigation labels are mutually exclusive per turn (0 hypotheses vs the ≥2 work gate).

**Load-bearing queries:**

```promql
# Per-gate emission rate over the last 24h. Healthy systems show non-zero
# rates on whichever gates the user traffic exercises. A sustained zero
# on a label that should be active is the regression signal.
sum by (gate) (rate(faultmaven_engine_owned_affordance_served_total[24h]))
```

```promql
# Gate-1 alarm: if INQUIRY turn volume is non-zero but gate1 emission is
# zero, the Gate-1 predicate or consolidator has regressed silently. The
# 2026-05-19 regression that prompted this counter looked exactly like
# this — LLM-emitted suggestions were going through, the engine wasn't
# substituting them, and intent metadata was missing.
sum(rate(faultmaven_engine_owned_affordance_served_total{gate="gate1"}[1h])) == 0
AND
sum(rate(faultmaven_inquiry_turn_total[1h])) > 0
```

**What a sustained zero on `gate1` means.** The consolidator (`engine_owned_affordances`) isn't returning a `gate1` tuple when it should. Likely causes: predicate logic regressed (`_gate1_is_pending` no longer detects the state), or the response builder stopped calling the consolidator, or some higher-priority branch is short-circuiting. Audit the response-builder branch in `milestone_engine/engine.py` against the predicate definition and `engine_owned_affordances` in `milestone_engine/affordances.py`, in lockstep.

**Note on `gate2` / `gate3`.** These labels are historical. Gate 2 (investigation path selection) and Gate 3 (post-mitigation continuation) were removed in redesign R5 — there is no prospective path fork — so neither label is emitted any more. The live gate labels are `disposition`, `gate1`, `insufficient_evidence`, `insufficient_evidence_restatement_held`, `restatement_held`, `not_yet_productive` and `treatment_blocked`.

**Enable the endpoint.** This counter records only with `ENABLE_METRICS=true`, and is exposed via `/metrics` only with `METRICS_EXPORTER=prometheus_http`. With the default (`METRICS_EXPORTER=none`), `curl http://localhost:8090/metrics` returns 404. Set both and restart FM.

## INV-29: independent-support bar + prior-cap telemetry

- `faultmaven_root_validation_blocked_support_count_total` — a ROOT with real causal-category support that cleared the generic validation bar was held at INCONCLUSIVE for lacking two independent causal supports (count, mutual-restatement collapse, or the `stance_confidence` filter). One increment per block event (state transition, never per fixpoint pass).
- `faultmaven_hypothesis_likelihood_capped_no_evidence_total` — an LLM likelihood update on a hypothesis with no confident supporting evidence links was capped at `NEW_HYPOTHESIS_MAX_PRIOR` (#573 B1).

**Healthy shape.** Transient blips on the block counter that clear within a few turns — the bar doing elicitation work (the context builder tells the model a SECOND INDEPENDENT observation is needed). The cap counter should decay to near-zero as the model learns from the `system_feedback` recovery message.

```promql
# Block events that never resolve into validations — sustained rate = bar too
# high for real traffic or the model keeps re-recording one datum. Judge
# against grounded-resolution outcomes, not this counter alone
# (cost-per-grounded-resolution is the metric that matters).
rate(faultmaven_root_validation_blocked_support_count_total[24h])

# Fiat-cap pressure: sustained non-zero = the model is asserting belief
# instead of linking evidence (prompt/elicitation drift).
rate(faultmaven_hypothesis_likelihood_capped_no_evidence_total[24h])
```

Matrix row: INV-29 in `investigation-invariants.md`; methodology §7.1 (*Independent-support bar*).

## INV-30: absence-trust discipline telemetry

- `faultmaven_counterfactual_refute_hedged_total` — **REMOVED (#987).** Its sole producer was the creation of an LLM-emitted REFUTES link on a `causal_absence` row, which INV-42 now refuses outright on both belief axes. Replaced by `faultmaven_absence_row_link_refused_total` (below).
- `faultmaven_absence_confirmation_bearing_rejected_total` — at RESOLVED execution, a metadata-qualified `causal_absence` row was refused as the confirmation citation because its content bears on a **different** chain than the root being confirmed. One increment per refused row per stamp evaluation — refusal leaves no marker on the case, so a retried RESOLVED execution re-counts the same rows; the rate is bounded by refused-rows-per-stamp × stamp evaluations, not by resolutions alone.

**Healthy shape.** Near zero. Any sustained bearing-rejection rate means confirmations are being recorded against the wrong candidate cause; inspect affected cases before trusting their `CONFIRMED`-grade harvests.

```promql
# Bearing refusals at the stamp: should be ~zero; each event is one
# resolution whose confirmation row talked about a different chain.
rate(faultmaven_absence_confirmation_bearing_rejected_total[24h])
```

Matrix row: INV-30 in `investigation-invariants.md`; methodology §7.3 (decisive counterfactual force) and §9.5 (confirmation-row qualification + bearing).

## INV-42: absence-row trust boundary + M6 precondition telemetry

- `faultmaven_absence_row_link_refused_total{axis,stance}` — an LLM-emitted evidence link on a `causal_absence` row was refused at apply time. Absence rows are stand-alone audit records and carry no model-authored stance on either belief axis. `axis` is `node` (chain `node_evidence_links`) or `hypothesis` (flat `hypothesis_evidence_links`); `stance` is what the model asserted. One increment per refused link.
- `faultmaven_m6_demotion_refused_total{reason}` — an M6 **counterfactual** (failed-fix) demotion was refused because its preconditions could not be established. The evidence-based demotion arm is unaffected and never appears here. `reason` is:
  - `no_fix_applied` — nothing was ever tried: no accepted SOLUTION `ProposedAction`.
  - `undatable_acceptance` — a SOLUTION *was* accepted but carries no `accepted_in_turn`, so "after the fix" cannot be dated. Only reachable on acceptances stamped before that field existed (#987), so this is a **transition** series that drains as in-flight cases close. **While it is nonzero it marks a real, bounded suppression of legitimate failed-fix demotions** — it is deliberately not folded into `no_fix_applied`, which would hide that window inside the benign baseline.
  - `no_cause_removal` — the latest fix ran, but no `causal_absence` row after it observes the cause removed. "I ran it, still failing" with no cause re-check may be an implementation error, which disconfirms nothing (#1927).
  - `no_persistence` — the cause was observed removed after the fix, but no `SYMPTOM_EVIDENCE` bearing on the problem is ordered after that observation: it predates the cause row, sits in the fix's own execution turn (where a pasted journal still carries the pre-fix failures), or is about something else (#1927).
  - `relapse` — the latest fix window FAILED as a relapse: the problem was observed gone after the fix, then observed again, and the window holds no disconfirmation (the cause observed removed, then the problem present, nothing gone in between). The problem went with the cause, so nothing disproves it; the gate still asks for a new fix (#2039). Window 0 counts: an out-of-band fix that relapsed (#2501), except on a case with an undatable acceptance, which keeps `undatable_acceptance` so that series stays visible. As for a dated window, it is the label of the latest decided window, even while a newer fix waits on its first observation.
  - `no_own_cause_removal` — the latest fix window FAILED with neither a relief nor a disconfirmation: the problem was seen again after a re-check of a root the fix did not address, before the fix's own cause was seen removed. It disproves nothing about that cause; the gate still asks for a new fix (#2586).
  - `pair_row_left` — the latest fix window FAILED with no relief, and the pair the record holds was read through a cause row that is no longer the window's (the cause was re-rooted since). It disproves nothing about the cause now identified (#2586).
  - `interception` — every fix the user ran was an interception (`ProposedAction.fix_kind`): none opens a fix window, so nothing disconfirms the cause (#2036 D2.3).
  - `resolution_confirmed` — the latest fix window SUCCEEDED: the cause observed removed and the problem observed gone, with no persistence before the relief. The problem demonstrably did NOT persist.
- `faultmaven_hypothesis_refutation_refused_total{source}` — a refutation was refused because nothing on record backs it: no evidence row linked REFUTES (unhedged) to the hypothesis or its chain, and no failed fix of it (#1911, INV-47). `source` is `model` (an emitted `state=REFUTED`) or `user` (a `hypothesis_action` refute). One increment per refusal.
- `faultmaven_m6_record_disconfirmation_total` — M6 demoted the identified cause because the latest fix window FAILED (`cause_assurance.fix_windows`: an executed SOLUTION, the cause observed removed after it, then the problem observed persisting with no relief in between), for a fix of that cause, and the model had not refuted it itself (#1927). One increment per demotion.

**Healthy shape.** `absence_row_link_refused_total` measures **prompt adherence**, not truth — the engine is correct either way; it is metered because the refusal HIDES the emission, and without it a model that routinely mis-links absence rows looks identical to one that follows the contract. A sustained rate on either axis means the stage instructions are not landing and the prompt needs work; `{axis="node",stance="refutes"}` specifically is the #987 incident shape (a success-confirmation row REFUTES-linked to the cause it confirms).

For `m6_demotion_refused_total`, a sustained `no_cause_removal` or `no_persistence` rate is an *elicitation* signal — the model refutes causes without recording the failed outcome the prompt's FAILURE PATH mandates (the cause re-checked, the symptom still there). A nonzero **`resolution_confirmed`** rate is a **defect** signal, not an elicitation one: something upstream is still routing a successful fix into the failed-fix path. Investigate rather than tune. **`undatable_acceptance` should trend to zero** as pre-#987 cases close; if it plateaus, acceptances are being written somewhere that does not stamp `accepted_in_turn`, and failed-fix demotions are being silently suppressed on those cases. The labels read the latest fix window (`cause_assurance.fix_windows`), the same outcome the readiness gate reads. They count refusals on the node-marker (latch) path only: the record trigger evaluates the same preconditions on every grounded recompute, where a refusal is the ordinary state of a case whose fix has not failed, so it is not metered.

A sustained `m6_record_disconfirmation_total` rate is an *elicitation* signal: the prompt's FAILURE PATH tells the model to refute a cause its fix disproved, and the engine is doing that refutation for it.

A sustained `hypothesis_refutation_refused_total{source="model"}` rate is also an *elicitation* signal: the model is ruling causes out by argument instead of linking the row that excludes them. The engine is correct either way (the hypothesis stays open). The `user` series counts refute clicks on hypotheses nothing on record refutes.

```promql
# Prompt adherence on absence rows, by axis. The refutes/node series is
# the #987 shape.
sum by (axis, stance) (rate(faultmaven_absence_row_link_refused_total[24h]))

# M6 refusals. 'resolution_confirmed' > 0 is a defect, not drift.
sum by (reason) (rate(faultmaven_m6_demotion_refused_total[24h]))

# Failed fixes the engine demoted off the record, the model not having refuted.
rate(faultmaven_m6_record_disconfirmation_total[24h])

# Refutations refused for want of data on record, by source.
sum by (source) (rate(faultmaven_hypothesis_refutation_refused_total[24h]))
```

Matrix row: INV-42 in `investigation-invariants.md`; methodology §7.2 (absence rows carry no model stance) and §9.3 (M6 establishes its preconditions).

## INV-31: MECE-arbitration hold telemetry

- `faultmaven_cause_identification_held_mece_total` — cause identification became MECE-contested: ≥2 simultaneously-validated DISTINCT standing roots stood unarbitrated (§7.1.2), holding `cause_state` at CANDIDATES and withholding the engine conclusion mirror. One increment per transition INTO the contest (edge-triggered on the persisted `cause_identification_contested` flag), never per turn while it stands. Duplicate emissions and same-live-causal-line roots do not count (they collapse to one cause); a counterfactually confirmed root settles the contest without an event.

**Healthy shape.** Near zero, and each event should clear within a few turns as discriminating evidence arrives (the context builder renders the discrimination ask on the contested roots). A sustained standing hold means the model keeps validating competing exclusive causes without running the test that separates them — an elicitation/search problem; the hold itself is the truth surface doing its job. Pair with the `cause_identification_mece_hold` WARNING (same event) for per-case forensics.

```promql
# MECE holds: each event is one case whose identification was withheld
# pending discrimination between competing validated causes.
rate(faultmaven_cause_identification_held_mece_total[24h])
```

Matrix row: INV-31 in `investigation-invariants.md`; methodology §7.1.2 (MECE arbitration).

## INV-32: solution-offer liveness telemetry

- `faultmaven_solution_offer_superseded_total{reason}` — a pending SOLUTION `ProposedAction` left liveness; `solution_proposed` is derived from live offers, so these events are what can move the DIAGNOSIS frame back out of "awaiting execution". One increment per superseded offer, labeled by reason: `reproposal` (a newer SOLUTION offer replaced it — the newest proposal IS the offer) and `license_lost` (the established-cause license that admitted the offer under M5 fell — failed-fix demotion, conclusion retraction, a MECE hold, or the working-conclusion proxy dropping below its bar (e.g. stagnation decay) — and the engine withdrew the offer rather than keep presenting a fix for a cause it no longer asserts).

**Healthy shape.** `reproposal` at a modest rate is routine iteration; a sustained high rate means the model churns fixes the user never executes (elicitation/UX signal). Note a single turn emitting N solution records counts N−1 intra-turn `reproposal` supersessions (only the last stands) — same-turn siblings are indistinguishable from cross-turn churn at the counter. `license_lost` near zero; each event is one case where a cause was established, a fix went on the table, and the license then fell — the withdrawal is the truth surface working. A sustained rate can mean the validation bars are admitting causes that don't survive (inspect INV-27/INV-29/INV-31 telemetry on the same window) OR that working-conclusion-proxied licenses are decaying under stagnation (check hypothesis-decay activity) — distinguish before suspecting this rule.

```promql
# Offer churn: fixes replaced before execution.
rate(faultmaven_solution_offer_superseded_total{reason="reproposal"}[24h])

# Withdrawn licenses: established causes knocked down after a fix was offered.
rate(faultmaven_solution_offer_superseded_total{reason="license_lost"}[24h])
```

Matrix row: INV-32 in `investigation-invariants.md`; lifecycle-logic §1.4 (state-update table). Pair with the `solution_offer_withdrawn` WARNING (same event, per-case forensics).

## INV-33: pending-action hygiene telemetry

- `faultmaven_pending_action_superseded_stale_total` — a shadowed DIAGNOSTIC pending `ProposedAction` was retired (`superseded_reason="stale_pending"`) when the SOLUTION offer it predated left pending state — WITHDRAWN on license loss OR ACCEPTED into TREATMENT — so it cannot resurface as the `<pending_action>` the LLM reads for compliance. One increment per retired action. MITIGATION is cause-independent (INV-32) and is never retired this way.

**Healthy shape.** Each stale retirement rides on a solution leaving pending (an acceptance or a `license_lost` withdrawal), so the rate is bounded by those transitions × open-diagnostic-asks-per-transition. A near-zero rate is normal — most offers have no stale diagnostic beneath them (a well-behaved investigation clears diagnostic asks before proposing a fix). A sustained rate means investigations repeatedly reach a fix with earlier evidence requests still open; if it correlates with `solution_offer_superseded_total{reason="license_lost"}` on the same window, read it as the same admission-bar / decay diagnosis.

```promql
# Stale diagnostic asks retired on solution withdrawal.
rate(faultmaven_pending_action_superseded_stale_total[24h])
```

Matrix row: INV-33 in `investigation-invariants.md`.

## INV-34: LLM-conclusion lifecycle telemetry

- `faultmaven_llm_rcc_cause_linked_total` — an LLM-authored `RootCauseConclusion` was attributed to a standing hypothesis (`validated_hypothesis_id`) by conservative single-STRONG-match lexical link at the per-turn recompute (§7.6). The link is what lets the disconfirmation-retraction lane reach an LLM conclusion. One increment per link written; an already-linked or unattributable conclusion does not count.
- `faultmaven_llm_rcc_retracted_disconfirmed_total` — an LLM-authored `RootCauseConclusion` was RETRACTED at source because its named cause was disconfirmed (M6 counterfactual refute / net-refutation, §7.3). The engine never re-authors the conclusion; it clears a proven-wrong one so no consumer asserts a disproven cause (NO-INCORRECT-CONCLUSION). Distinct from the MECE-contest READ-suppression, which mutates nothing and is counted by `cause_identification_held_mece_total`.

**Healthy shape.** Both sit near zero once a case's cause is named. A sustained `cause_linked` rate is benign (models re-wording the same cause each turn without a stable link) but a sustained *retracted* rate means models keep concluding causes that fixes then disconfirm — the same failed-fix signal as `solution_offer_superseded_total{reason="license_lost"}`; correlate them. A `cause_linked` rate near zero while cases reach RESOLVED is expected — most conclusions are engine-mirrored or need no retraction. Read `retracted` beside `absence_confirmation_*` and the M6 demotion logs for the disconfirmation story on a given deployment.

```promql
# LLM conclusions linked to a cause (attribution rate).
rate(faultmaven_llm_rcc_cause_linked_total[24h])
# LLM conclusions retracted on disconfirmation (the load-bearing signal).
rate(faultmaven_llm_rcc_retracted_disconfirmed_total[24h])
```

Matrix row: INV-34 in `investigation-invariants.md`; methodology §7.6.

## INV-36: hypothesis-dedup telemetry

- `faultmaven_hypothesis_dedup_skipped_total` — an LLM-emitted `hypotheses_to_add` item was skipped as a duplicate of a standing (non-terminal) or same-batch hypothesis (`hypothesis_statements_duplicate` — a fail-open 0.8 mutual mirror with a negation-polarity guard, stricter than the §7.1.2 fold, §7.8). Protects the ≥2-active work gate — the axis that separates `INSUFFICIENT_EVIDENCE` from `NOT_YET_PRODUCTIVE` — from duplicate inflation. One increment per skipped item.

**Healthy shape.** Near zero. A sustained-nonzero rate is **not** a soundness alarm (the dedup already held the gate; nothing wrong was concluded) but a signal that the model is re-emitting causes it already posited — usually because it is not being shown, or not attending to, the standing hypotheses. The recovery is context/prompt-side (strengthen the standing-hypothesis block, or investigate why the model is not reading it), not an engine change. Read it beside work-gate crossing volume: a high skip rate on cases that never cross the gate honestly means the model is spinning on one idea — a `NOT_YET_PRODUCTIVE` shape the dedup now keeps the engine from mistaking for productive work.

```promql
# Duplicate hypotheses skipped (attend-to-standing-hypotheses signal).
rate(faultmaven_hypothesis_dedup_skipped_total[24h])
```

Matrix row: INV-36 in `investigation-invariants.md`; methodology §7.8.

## INV-37: closed-gate resolve-preservation telemetry

- `faultmaven_close_pivoted_to_resolve_total` — an accepted CLOSE offer was pivoted to a RESOLVED offer at *confirm* time because the case had become resolvable (`assess_closure_readiness` → `SUGGEST_RESOLVE`) since the close was offered. The confirm-time guard in `confirm_open_offer` answered the close `pivoted` and opened a RESOLVED offer instead of recording a resolvable case as closed-unresolved. One increment per confirm-time pivot.

**Healthy shape.** Near zero. The proposal-time SUGGEST_RESOLVE pivot already catches the common case (a close requested on an already-resolvable case), so this counter fires only on the narrow window where a resolution confirmation (a qualifying `causal_absence` and a `symptom_absence` at or after it) lands *between* a close proposal and its confirmation. A non-zero value is **not** a soundness alarm — it is the guard doing its job (a resolvable case was kept from closing) — but a rising trend means resolvable cases routinely reach the *close* handshake, worth investigating on the proposal-time path (are close proposals being emitted while resolution was imminent?). It is never evidence the guard is unsound.

```promql
# Confirm-time close→resolve pivots (resolvable case kept from closing).
rate(faultmaven_close_pivoted_to_resolve_total[24h])
```

Matrix row: INV-37 in `investigation-invariants.md`; lifecycle-logic §1.2 (SUGGEST_RESOLVE pivot).

## INV-39: provider-floor work-gate crossing (§5.2)

- `faultmaven_work_gate_crossed_total{provider}` — a case crossed the §5.2 work gate (≥2 hypotheses across ≥2 categories with ≥2 evidence) for the first time, labeled by the CHAT provider driving the investigation. One increment per case (latched on `InvestigationProgress.work_gate_crossed`); a later drop below the gate never re-counts. This is the metric surface for the "provider floor" the design has documented since the insufficient-evidence work: `work_gate_passed` is the observability primitive for whether a *configured* provider gets real diagnostic work across the gate.

**What it is (and isn't).** This is a **provider-health** signal, not a per-case verdict and not an engine gate — it never changes engine behavior. A single honest UNRESOLVED case that never crosses is normal (the case may simply have no groundable cause from available data). The signal is in the crossing rate **normalized by that provider's investigation volume**: a provider carrying heavy investigation traffic but crossing the gate rarely is mis-provisioned (too weak to populate a differential — the incident shape, `gemini-3.1-flash-lite` spinning without ever crossing). Read it beside the boot-time tool-calling capability gate (`config/investigation_capability.py`): that gate catches a provider that *can't* gather evidence at startup; this metric catches, at runtime, a provider that *doesn't* build a differential.

The load-bearing read is a **ratio** — crossings over volume — using the per-provider turn counter `faultmaven_investigating_model_turns_total{provider, reason}` (`lifecycle_metrics.py`: one increment per INVESTIGATING model turn whose reply is the model's own, by why its prompt fell back, `none` for none) as the volume denominator. There is no per-provider case counter; the router's `llm_requests_total` counts routed calls, several per turn, not turns:

```promql
# Per-provider crossing rate — the numerator.
sum by (provider) (rate(faultmaven_work_gate_crossed_total[24h]))

# Provider floor: crossings per unit of that provider's investigation volume.
# A value near zero for a provider with non-trivial turn volume is the
# mis-provisioning signal.
  sum by (provider) (rate(faultmaven_work_gate_crossed_total[24h]))
/ sum by (provider) (rate(faultmaven_investigating_model_turns_total[24h]))
```

Matrix row: INV-39 in `investigation-invariants.md`; insufficient-evidence-handling §5.2 (provider floor).

## INV-41: #673 dual-authoring retirement gate (backstop-reliance)

- `faultmaven_resolution_cause_leg_total{provider, leg}` — at each RESOLVED transition, which leg of `_cause_identified` licensed the resolution: `chain` (`cause_state=IDENTIFIED`, a validated chain root — healthy), `rcc` (the LLM free-text `root_cause_conclusion` backstop), `working_conclusion` (the engine working-conclusion proxy backstop), or `none` (resolved on causal-absence alone, no identified cause). One increment per resolution, emitted at the shared resolution finalizer (`finalize_resolution_truth_surface`, called by both the chat executor and the dashboard/API resolve) so every resolve surface is covered. The leg is read **pre-stamp** — before the finalizer's confirm-stamp promotes a count-held/decayed root to IDENTIFIED — so a backstop-licensed resolution is never mislabeled `chain`. Labeled by the CHAT provider (resolved from `settings.llm.chat_provider`).

**What it is (and isn't).** #673 — retire the LLM free-text conclusion and derive it from the validated chain — is the design's recorded endpoint (methodology §7.7), **gated** on "reliable chain-grounding". This metric turns that prose gate into a number. It is **metric-only** — it never changes engine behavior. The load-bearing read is the **backstop-reliance rate** per provider: the fraction of resolutions licensed by a backstop leg (`rcc` + `working_conclusion`) rather than the validated `chain`. Retiring the free-text backstop while that rate is materially non-zero **at the INV-39 provider floor** would strand exactly those resolutions — a NO-COLLAPSE regression for the weakest supported provider. A single backstop-reliant resolution is normal; a **sustained** rate at the floor is the retirement blocker.

```promql
# Backstop-reliance rate per provider — the #673 retirement gate.
# Retirement is safe only when this trends to ~0 at the provider floor.
  sum by (provider) (
    rate(faultmaven_resolution_cause_leg_total{leg=~"rcc|working_conclusion"}[7d])
  )
/ sum by (provider) (rate(faultmaven_resolution_cause_leg_total[7d]))
```

Read it beside INV-39: INV-39 says whether a provider builds a differential at all; INV-41 says, of the resolutions it does reach, how many still lean on the free-text backstop instead of a validated chain. Both must clear at the provider floor before #673 can proceed.

### Companion read: how often the chain outranks the conclusion

- `faultmaven_rcc_precedence_inversion_total{provider}` — one increment each time the per-turn recompute **replaced** an LLM-authored `root_cause_conclusion` with the chain-derived mirror because a standing validated, uncontested root exists (methodology §7.7). It counts replacements only: a mirror refreshing another mirror, a first mint onto an empty conclusion, and a no-op turn all count nothing. Labeled by the CHAT provider, same resolution rule as `resolution_cause_leg_total`.

This is the demand-side companion to the backstop-reliance rate. Where INV-41 measures resolutions that had *nothing but* the fallback, this measures investigations where the chain was strong enough to take the conclusion over. A provider whose inversion rate is high while its backstop-reliance rate is low is already effectively chain-authored — the shape #673's retirement is waiting for. A near-zero inversion rate with sustained case volume means models are not grounding roots, not that the precedence is off.

```promql
# Conclusion replacements per resolved case, per provider.
  sum by (provider) (rate(faultmaven_rcc_precedence_inversion_total[7d]))
/ sum by (provider) (rate(faultmaven_resolution_cause_leg_total[7d]))
```

Kill switch: `FAULTMAVEN_CHAIN_AUTHORED_CONCLUSION=false` restores conclusion-wins precedence; the counter then stays flat by construction, so read a sudden flatline against the flag before reading it as a grounding regression.

Matrix row: INV-41 in `investigation-invariants.md`; methodology §7.7 (#673 gate and the precedence it now carries).

## Outcome prose in the model's reply (#2811)

- `faultmaven_narration_outcome_prose_total{provider, set}` — an INVESTIGATING model turn whose own `agent_response` states an outcome in prose, against the prompt's rule to state the problem confirmed, a root cause identified or a fix or a mitigation that worked only through the structured fields (the engine states the record under the reply). One increment per matching `set` per turn: `root_cause` ("the root cause is identified / confirmed / eliminated …"), `fix` ("the fix worked / held …"), `problem` ("the issue is resolved / fixed …"), `problem_confirmed` ("the problem is confirmed", "the symptom is verified"), `mitigation` ("the mitigation is verified / holding …"). The phrase sets are `response_synthesis.OUTCOME_PROSE_SETS` (an auxiliary may carry up to two adverbs: "has now been resolved", "has now been fully resolved"). A phrase whose clause holds a negation from a closed list before it is not counted; the clause starts after the last `.!?;:,`, line break, em dash, spaced hyphen or "but". A synthesized placeholder is never counted, nor a turn answered from the minimal fallback prompt (the budget backstop's starvation or overflow fallback, or the provider context-length retry), which carries no rule (`assembly.PromptReport`). Every series exists from import, at 0.
- `faultmaven_investigating_model_turns_total{provider, reason}` — its denominator: one increment per INVESTIGATING model turn whose reply is the model's own, by why the minimal fallback prompt replaced the investigating template: `none` (it did not: the full prompt, which carries the rule), `starvation`, `overflow` or `context_length` (§"Prompt budget" below). Every series exists from import, at 0.

The rule line costs about 46 tokens of the cached prefix (37 before #3046 S3c added a fix that worked, 43 before #3053 S3d-4 added a mitigation), so the budget backstop's starvation boundary (template overhead + reserve + margin + `min_viable`) moved up by that much: a turn that sat within 46 tokens of it now falls back, and counts only as fallback volume (`reason!="none"`).

**What it is (and isn't).** An **upper bound**: a conditional ("once the root cause is confirmed") and an engine clause the model copied both count. It never changes a reply. No alert rule reads it: it is read on demand, per provider against that provider's turn volume, and a rate worth acting on is filed as an issue with its numbers. INV-40 does not widen to these sets ([#2811](https://github.com/FaultMaven/faultmaven/issues/2811), ruled 2026-11-28).

```promql
  sum by (provider, set) (rate(faultmaven_narration_outcome_prose_total[7d]))
/ on (provider) group_left
  sum by (provider) (rate(faultmaven_investigating_model_turns_total{reason="none"}[7d]))
```

## Prompt budget (#3411)

Whether `PROMPT_TARGET_TOKENS` is enough for real cases, read from the turns themselves. Every signal is computed where the prompt is assembled, from sizes the allocator and the evidence renderer already hold. A section is **squeezed** when its allotment is more than 8 tokens under its uncut size (`context_builder/allocation.py`). Its **cause** is `cap` when its own cap cut it (the journal's `PROMPT_JOURNAL_MAX_TOKENS`, the conversation's `CONVERSATION_HISTORY_MAX_TOKENS`) and `budget` when the target did. Only a `budget` cut argues for a larger target.

- `faultmaven_investigating_model_turns_total{provider, reason}` (above) — why a turn fell back: `starvation` (the case did not fit the target), `overflow` (it exceeded the model's hard ceiling) or `context_length` (the provider refused it and the turn was retried). A starvation fallback at the default target is a defect on its own.
- `faultmaven_prompt_allocation_turns_total{turn_band, squeezed}` — every turn whose prompt went through the allocator, any state, by `turn_band` (`1-3`, `4-6`, `7-9`, `10-14`, `15+`) and its worst cut over its builds: `none`, `cap` or `budget`.
- `faultmaven_prompt_section_squeezed_total{section, cause}` — once per squeezed section per turn. Sections: `evidence`, `conversation_history`, `investigation_journal`, `standing_facts`, `kb_results`, `tool_results`, `entity_highlights`, `working_conclusion`, `evidence_needs`, `user_message`.
- `faultmaven_prompt_uncut_tokens{turn_band}` — the assembled prompt plus what the budget withheld from it: the prompt's size with no section cut for budget, and the distance to the fallback cliff. It is not a target that would admit it, since evidence's bound is a share of the section budget. A cap cut adds nothing, as no target removes it.
- `faultmaven_prompt_overflow_actions_total{action}` — per event, the backstop changing a prompt short of the fallback: `trimmed` (re-assembled within the hard ceiling) or `message_gave_way` (the user's message cut in place).

Each turn also logs one INFO `prompt_allocation` line and keeps the same record on its turn history (`TurnProgress.prompt_allocation`, never rendered into a prompt): the target and hard ceiling, the assembled and uncut totals, `{natural, allotted, cause}` for each section cut, the fallback reason, and the journal's entries and those not shown whole by `entry_type`. The record is the last build's; on a fallback turn its sizes are the prompt assembled before the fallback replaced it. The conversation renders a fidelity, not a size, so it is judged on the fidelity it rendered against the one its own cap admits.

**Limits.** Evidence's uncut size leaves out its fixed item caps (the per-item character cap, the five most recent engine inferences), which are not budget. The exception is a prompt built with the files' room (`prompt-token-budget-allocation.md` §7): there a file longer than the item cap counts at the size the room would show. So steps that can search no file report `evidence` as squeezed by `budget`, and a larger uncut size, more often than steps that can, while showing no less. A question on a resolved or closed case is answered through its own prompt build, which is not counted. `overflow` needs a known window: a model nobody curated (a local server's, an unlisted one) has none, so its turns never report it; `/admin/config/status` reports `prompt_budget` as applied.

```promql
# Share of turns the target cut, by turn band
  sum by (turn_band) (rate(faultmaven_prompt_allocation_turns_total{squeezed="budget"}[7d]))
/ sum by (turn_band) (rate(faultmaven_prompt_allocation_turns_total[7d]))

# p90 uncut prompt, late turns
histogram_quantile(0.9, sum by (le) (rate(faultmaven_prompt_uncut_tokens_bucket{turn_band="15+"}[7d])))
```

A target change is decided on real (non-simulator) traffic and a live A/B, with the adapter, frontend and docs changed together, never on these counts alone.

## Conventions for adding new lifecycle metrics

Any new counter added to `lifecycle_metrics.py` should follow the same shape:

1. **Pair every rule-fire with a rule-outcome.** A guard that "fired N times" tells you nothing about whether the design goal was achieved; the ratio of fires to outcomes does.
2. **Name from the invariant.** `faultmaven_<invariant_property>_<event>_total`. Future audits should be able to map a metric back to its INV-XX row by name alone.
3. **Document in the matrix.** Reference the metric pair in the relevant INV-XX row's Enforcement column under `*Outcome telemetry:*`. Cross-reference back to this doc.
4. **Document the load-bearing query.** A counter without a documented ratio query is half-instrumentation. Future on-call needs to know what to compute, not just what to look at.

Composition seams (cross-tier dependencies in the matrix) are the natural candidates — they're where prompt-only enforcement and code-guarded enforcement cooperate, which is exactly the seam class most prone to dynamic drift.

## Terminal confirmation channel (#1748, observable behind #723)

**Question:** was a terminal transition confirmed by a bare weak token (`ok`, `okay`, `sure`, `sounds good`, `looks good`, `lgtm`) and did it prove spurious?

**Counters:**

- `faultmaven_terminal_confirmation_total{via, to_state}` — one increment per terminal transition a user's confirmation executed at the engine's pending-transition gate (the path confirmations take). `to_state` is `resolved` or `closed`. `via` is how the user confirmed. Since #1783 (ruling (a)) a terminal proposal executes only on its click or on a **bare** typed consent (`transition_consent.confirmation_token_class`). Exactly, a bare reply is the words of one consent token valid for the proposal's target, with any whitespace, any listed positive emoji, Slack shortcode (`:+1:`, `:white_check_mark:`) or emoticon (`:)`, `=)`, `(y)`), before, between or after the token's words, any emoji modifier (the presentation selectors U+FE0E and U+FE0F, the skin tones) on the emoji or symbol it follows, and only `.` `!` `,` trailing. A decoration inside a word splits it, and a modifier after a letter, a digit or a space stays (`o🏽k`, `ok🏽` and `yes` + U+FE0E are not bare). An invisible character or a wrapping mark (`**yes**`, `"yes"`) is not a decoration, so such a reply executes nothing and counts nothing (#1840). So there are three labels:
  - `intent` — a click on the DECIDE confirmation card. A status-dropdown re-pick of the pending target is not one: it re-shows the card and counts nothing (#1838);
  - `explicit_token` — a bare explicit token (`yes`, `yes!`, `yes 👍`, `yes :+1:`, `go ahead`, `that's right`, `that’s right`);
  - `weak_token` — a bare weak token, #723's term (`ok`, `ok!`, `ok :)`, `ok 👍`, `ok :+1:`, `ok =)`, `lgtm`).

  A typed reply that says more than one token (`ok go ahead`, `yes please close it`, `ok, don't close it yet`, `ok :D`) executes nothing and counts nothing: the gate re-asks it. Those turns were counted as `explicit_prefixed`, `weak_prefixed` and `typed_other` before #1783; the three labels are removed, and a stored record carrying one loads with no channel. The INV-37 close-to-resolve pivot executes nothing and counts nothing.
- `faultmaven_terminal_followup_total{via, to_state}` — one increment when the turn **immediately after** the confirming turn is a message the user typed, by the same `via` and the state the case is in. Typed means all four of: non-blank text (an empty turn is an orientation request); no effective intent (the one the service settles on, so a client-sent GREETING it re-derives from the text counts); not one of the ack turn's own cards; and not a **resubmission** — text equal, stripped and lowercased, to the confirming turn's own message is a double submit or a retry of the confirmation and carries nothing new, so it is not a follow-up. The runbook and regenerate cards carry no intent and arrive as their text; `terminal_card_action` recognises them with the case's state (runbook cards only on a RESOLVED case), exactly as the terminal handler dispatches on them.

Both label sets are bounded enums (`TerminalConfirmedVia`, `CaseState`), never the user's text. **Every series exists from process start, at 0:** each `via` × `resolved`/`closed` child of both counters is created at import. A labelled counter otherwise creates a series on its first increment, born at 1, and `increase()` cannot see that first event — and #723's series are the rare ones.

**When they count.** Both are counted by the investigation service after the turn's **one** commit (`turn_messages._emit_committed_turn`, run by the turn's settlement, #1882), the one point every route passes through, and read from the committed turn records: the confirming turn's record carries `terminal_confirmed_via`, so the next turn finds it on its predecessor and every later turn finds a predecessor that carries none. A turn that fails at that save and is retried counts once, and a route that never reaches the engine (a greeting) counts like any other.

**What is not counted.** Neither loss depends on the channel, so neither biases the `weak_token`-against-`explicit_token` comparison.

- **Nothing of a confirming turn that fails.** The transition, its record and its report commit together in the turn's one commit (#1882), so a confirming turn that fails commits none of them and counts nothing; the case still holds the offer, and the user's retry of the same confirmation executes it and is counted then, once. (Before #1882 the engine committed the transition at its own earlier save, and a failure after it lost the confirmation for good.) What can still be lost is a turn that committed and whose response was lost (a dropped connection, a crash after the commit): it counts as it committed, and the retry is a turn on the now-terminal case.
- **The follow-up of a confirmation whose next turn was a click** (a card, or any message carrying an intent). The follow-up is the turn immediately after the confirming turn only; a typed message after that click is not counted.

**#723 trigger 1, as a query** — the follow-up rate of a bare weak token against a bare explicit token, over 30 days. The numerator is `or`-ed with a zero vector over the denominator's labels, so a channel with confirmations and no follow-ups reads 0 rather than no data:

```promql
(
  sum by (via, to_state) (increase(faultmaven_terminal_followup_total{via=~"weak_token|explicit_token"}[30d]))
  or
  0 * sum by (via, to_state) (increase(faultmaven_terminal_confirmation_total{via=~"weak_token|explicit_token"}[30d]))
)
  /
sum by (via, to_state) (increase(faultmaven_terminal_confirmation_total{via=~"weak_token|explicit_token"}[30d]))
```

The signal is the `weak_token` rate against the `explicit_token` rate, not either alone: a follow-up is not proof of a spurious close ("thanks" is a follow-up).

**#723 trigger 2 cannot occur.** A dropdown INQUIRY → INVESTIGATING is refused at engine entry since #1624 (`earned_edge_refusal`; from INQUIRY, `USER_SELECTABLE_ACTIONS` offers only CLOSED), so no counter exists for it.

Matrix row: INV-03 in `investigation-invariants.md`.

## Refused confirmation clicks (#1812)

**Question:** how often does a user click a confirmation card for an offer that is no longer the one standing, and does any client send clicks that name no offer?

Every confirmation card names the offer it presents: its intent carries `proposal_id`, the pending proposal's `proposed_at` for a terminal offer (fresh on every proposal, the INV-37 CLOSE→RESOLVE pivot included), and a digest of the statement shown for Gate 1. A click (an untyped `confirmation`, either value) executes only when it names the offer standing when it arrives. Any other click executes nothing, withdraws nothing and records nothing; the reply is "That button was for an earlier offer that's no longer open." followed by the standing offer and its card, or the line alone when nothing a click can answer is standing, with no LLM call. A typed reply is not a click: the resolver mints no intent for a resolve, close or revision card (#2222), and only a whole bare token answers one; a typed Gate 1 mint is not key-checked and commits only on a bare consent (#1794).

**Counter:**

- `faultmaven_confirmation_click_refused_total{gate, reason}` — one increment per refused click. `gate` is what was standing: `terminal` (a pending RESOLVED or CLOSED), `gate1` (the problem-statement confirmation), `revision` (a pending statement revision) or `none`. `reason` is `stale` (the click named another offer) or `untargeted` (it named none). Every series exists from import, at 0.

An `untargeted` click gets the same "earlier offer" line as a stale one: from the user's side both are a button for an offer that is not the one open now. It comes from a card rendered before the keys shipped, or from a client that builds a confirmation intent by hand instead of forwarding a suggestion's intent verbatim (Copilot's marker-rendered buttons, faultmaven-copilot#291).

A refused click on Gate 1 re-shows the statement and its pair, so it also increments `faultmaven_engine_owned_affordance_served_total{gate="gate1"}` and `faultmaven_gate1_statement_composed_total` once each; INV-01's ratio above is unaffected.

**Queries:**

```promql
# Clicks that named no offer, by what was standing. A sustained non-zero
# rate after cards rendered before the change have aged out means a client
# is not forwarding the suggestion's intent verbatim.
sum by (gate) (increase(faultmaven_confirmation_click_refused_total{reason="untargeted"}[24h]))

# Stale clicks per terminal offer answered by a click.
sum(increase(faultmaven_confirmation_click_refused_total{gate="terminal", reason="stale"}[7d]))
  /
sum(increase(faultmaven_terminal_confirmation_total{via="intent"}[7d]))
```

The Gate-1 key changes whenever the model re-emits the statement with any internal edit, so a card from before the edit is refused once; a sustained `gate1`/`stale` rate is that cost, measured.

Matrix row: INV-26 in `investigation-invariants.md`.

## LLM cards that would send a bare gate reply (#1839)

**Question:** how often does the LLM write a DECIDE card whose click would send a text the consent gate reads as a bare reply?

An LLM-written DECIDE card carries no intent, so its click arrives as its payload text alone, which the server cannot tell from typing. A card whose payload is `Proceed`, `Yes` or `Not yet` would therefore answer whatever offer stands when it is clicked, possibly turns later. So `_flatten_follow_ups` never ships one whose payload `is_bare_gate_reply` accepts (a bare consent to either terminal target, every bare Gate-1 consent with it, or a bare decline), as written or as a client sends it (`card_reads_as_bare_reply`: invisible characters removed and whitespace trimmed). The card sends its label instead. It is dropped when its label reads as a bare reply too, or when the label would not pass the payload's own safety nets (a command, a false results handoff). Each rewrite and each drop is logged at INFO with the card's label, and the log line says which.

**Counter:**

- `faultmaven_llm_decide_card_bare_payload_total{action}`: one increment per such card. `action` is `label` (the card now sends its label) or `dropped` (the label was bare too, or would not stay a DECIDE payload, and the card was not shipped).

It is not an error counter: the rule is working when it fires. Engine-authored cards carry an intent naming their offer and never pass through this seam.

**Query:**

```promql
# Cards the rule touched, by what it did. A sustained rate says the LLM keeps
# writing bare-reply payloads; a high `dropped` share says it writes cards
# that are nothing but a yes or a no. Either is a prompt question, measured
# here before any prompt changes.
sum by (action) (increase(faultmaven_llm_decide_card_bare_payload_total[7d]))
```

Matrix row: INV-26 (d) in `investigation-invariants.md`.

## Case duration and terminal-summary reliability (#791)

**Questions:** how long, on the wall clock, does a case take to reach a terminal state; and how often does the automatic terminal summary fail?

**Duration gauge:** `faultmaven_case_duration_seconds_quantile_7d{to_state, quantile}` (`quantile` is `0.5` or `0.95`), published beside `faultmaven_case_resolution_turns_quantile_7d` by the funnel collector (`infrastructure/observability/funnel_metrics.py`), which re-queries the `cases` table every 30 seconds. Both quantile gauges cover a trailing 7-day window on `closed_at`: only cases closed in the last 7 days count. Each such case in the investigation population (`resolved` plus every close except `inquiry_only`) contributes `closed_at - created_at` in seconds to its `to_state`. A case with a missing or unparseable timestamp, or `closed_at < created_at`, contributes nothing. An empty `to_state` reads NaN. The count gauge `faultmaven_cases` stays all-time. These are gauges over the cases in the table, not rates.

**Summary counter:** `faultmaven_terminal_summary_total{summary_type, outcome}`, one increment per automatic terminal-summary attempt (`TerminalTurnHandler.auto_generate_report`). `summary_type` is `resolution_summary` or `closure_summary`; `outcome` is `generated` (a report with content came back), `empty` (no report or empty content), `failed` (generation raised) or `skipped` (the CLOSED substance gate declined). Every series exists at 0 from import.

`skipped` is counted whether or not a report service is configured, because the substance gate runs first. Not counted: a generation that is never attempted because no report service is configured, an unexpected case state, and regeneration or API-triggered summaries.

```promql
sum by (summary_type) (increase(faultmaven_terminal_summary_total{outcome="failed"}[7d]))
  /
sum by (summary_type) (increase(faultmaven_terminal_summary_total{outcome=~"generated|empty|failed"}[7d]))
```

## Case outcome record conflicts (#2615, #2636)

**Question:** how often does a decider decide on something the case outcome record (`progress.outcome`) does not state?

**Counter:** `faultmaven_case_outcome_conflicts_total{field}`, every series at 0 from import. Each is counted once, when a saved record first carries it (#2689): after the turn's commit or the REST close's save, never on a failed or cancelled commit, a retried attempt or a commit only the turn receipt vouches for (a commit that lands and then times out, #2280, undercounts). The backfill counts in its own process, which is never scraped: it prints what it counted instead, and a dry run counts nothing. By record field: a carried final verdict a fresh derivation disagrees with (`attempts.window`, `attempts.accepted_in_turn`, `resolution.confirmed_row_ids`, `closure`), or a FAILED window that took a later disconfirmation pair, once, an addition and no disagreement (`attempts.window.disconfirmation`, #2728), counted when the saved record holds it at a first-read turn the record loaded before the write did not, so a disagreement read gone and then read again counts again. By code: a decision whose resolution reason, closure verdict, problem status, identified cause or, for the pending check, why its check holds (`resolution.pending_check_reason`) the cycle's stored record does not state, on each narration of it (`narration.<code>`, one series per code `narration/codes.py` `DECIDED_FROM` compares: the pending check and every offer code). One decision logged under two codes (step 2's pending check and its needs-info request) is counted once, and the pending check's held reason is compared only where its resolution reason agrees (`REFINES`), so a pending check counts at most one conflict. A cycle whose record write failed counts nothing. A decision in conflict still renders the record, but in the four cases ruled on 2026-11-26, which keep their decider's text and are counted all the same: a readiness ask over a record reading CONFIRMED, a readiness ask over a pending check with no request text, a resolve offer over a record whose reason is not CONFIRMED (the deferred resolve: whose closure eligibility differs), and a closure offer whose eligibility differs (#3053 S3d-3). The fix-window deciders read the record's carried verdicts (#3046 S3a-2), so an `attempts.window` count is a fresh read the record overrides. The in-cycle deciders derive fresh by design, as the record's declared sources (#3053 S3d-3, ruling Q4), so a `narration.<code>` count is expected on the four ruled cases, which are counted disagreements by design; a disagreement outside them is worth reading.
