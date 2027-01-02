# Prompt-Sizing Optimization

> **Status: IMPLEMENTED — on `main`.** Prompt-sizing enforcement and the
> allocator single-path landed in #612; the observability that makes it
> measurable landed alongside — logging render (#617), `spend_weighted_tokens`
> emission + `gpt-4.1-mini` pricing (#618), and `claude-sonnet-4-5` pricing
> (#636). The remaining durable/ephemeral prefix segregation (§4.3) is deferred
> to issue #613.
>
> Umbrella design for cutting per-turn prompt token consumption. It sits above
> two existing detail docs and does not duplicate them:
>
> - Per-call budget & allocator: [`prompt-token-budget-allocation.md`](./prompt-token-budget-allocation.md)
> - Evidence block assembly: [`evidence-context-assembly.md`](./evidence-context-assembly.md)
>
> The per-turn budget and the tool-loop caching contract (§4.3) are new here; the
> per-call jar (§4.1) and the evidence render (§4.2) build on the two docs above.

---

## 1. The measured problem

Local measurement (playbook S9 — OpenSSH_2k.log, 5 turns with tool searches),
read from the `turn_token_spend` per-turn tracker and a per-call `llm_call`
probe, provider `fireworks`/`minimax-m3`:

| Metric | Measured |
|---|---|
| Prompt (input) tokens / turn | ~46.6K (232.9K over 5 turns) |
| Output tokens / turn | ~1.7K (8.5K over 5 turns) |
| **input : output** | **~27.5 : 1** (output = 2.5% of tokens) |
| LLM calls / turn | ~2.8 (14 over 5 turns) |
| Per-call prompt size | **every call 21.6K–26.1K — no cheap calls** |
| Prompt tokens / turn (in + cache_read) | ~66K |

The spend is **input-dominated**, not output- or fallback-driven: the tool loop
is 2–3 calls/turn (not a storm), and every call — including the ones that emit a
tiny tool-call (~180 output tokens) — carries a ~22K prompt.

## 2. Root causes

| # | Cause | Mechanism | Provider-dependence |
|---|---|---|---|
| **A** | **Evidence dump in the base prompt** | The assembled base is ~22K, of which **~19K is the evidence block**. `_effective_evidence_char_budget` fills `evidence_budget_fraction (0.6) × prompt_budget × 4` chars with the file `file_extract`, even in Directed-Analysis turns where `search_file` exists to fetch specifics on demand. Today the cap is a share of the section budget, and most steps that can search no file also fill what the target leaves empty ([Prompt Token Budget §2.1](./prompt-token-budget-allocation.md), rule 4). | independent (assembly) |
| **B** | **Tool-loop re-send multiplier** | `_tool_augmented_generate` re-sends the growing `messages` list (base + accumulated tool calls/results) on every iteration. `cache_prompt=True` is set, but only Anthropic honors it — other providers pop it, so the full ~22K base is re-sent at full price each of the ~2.8 iterations. | worse off-Anthropic |
| **C** | **Whole-prompt jar not enforced** | The priority-greedy allocator that bounds the whole assembled prompt to `PROMPT_TARGET_TOKENS` was dark-launched behind a flag while the live path was an obsolete char-based assembly that capped sections independently, never summed them, and omitted the ~5K template — landing near budget by luck. *(Resolved: the allocator is now the only assembly path — §4.1.)* | independent |
| **D** | **No per-turn budget** | Nothing sums the tool-loop calls against a turn-level ceiling; the ~2.8× multiplier is invisible to any control. | independent |

`classify_query` is mechanical (regex, not billed) and is **not** a cause.

## 3. Goals (confirmed)

1. **Per-call prompt ceiling — 32K flat.** Keep `PROMPT_TARGET_TOKENS = 32000`,
   clamped by the model window. Enforce it by enabling the allocator (§4.1). The
   real savings come from goals 2–3, not from lowering this number.
   **Raising it to 36K was tested and not adopted (2026-12-13, #3395).** At 32K
   the KB results, working conclusion and journal were cut on 709, 247 and 174
   of 2,456 replayed stored turns, and on none at 36K; above 36K the extra
   room buys only older evidence, which its cap strands by design. A paired
   test then sent 100 stored late turns to the chat model at both sizes, twice
   each, and a blind judge (Sonnet 5.5, after Haiku 5.5 failed its known-worse
   control) compared the replies on 40 of them: 36K was materially preferred
   on 9 turns, 32K on 14, with 17 ties, against a required net gain of 10
   points; the 36K material-error rate was not lower. The same prompt sent
   twice drew a material preference on 6 of 20 pairs, so run-to-run variation
   is as large as the size effect. Indicative, not acceptance: simulator
   cases, short user messages, and single-shot sends with no tool recourse.
   The question is answered for this corpus. Case room is won back by
   shrinking the fixed template, not by raising the target. The one exception is
   the answer after a gathering step whose model is shown the reply schema in the
   request's format (#3726): it grows by no more than the schema's text it is no
   longer sent
   ([Prompt Token Budget §7](./prompt-token-budget-allocation.md)). That is not the
   36K that was tested, which grew every step's request, those that can open a file
   too, and still sent the schema twice. This request is no larger than before.
2. **DA-turn evidence = structural index + addressable stub only.** In
   Directed-Analysis turns the base carries the file's addressable stub (`file_id`,
   `data_type`, `file_backed`) + `search_map`, **not** the ~19K `file_extract`; the
   agent fetches specifics via `search_file`. A file with nothing stored keeps its
   `file_extract`, since `search_file` cannot read it (#2375). Target: ~19K →
   ~3–5K base (§4.2).
3. **Per-turn total budget — ceiling + alert + cached base.** Introduce a
   per-turn token ceiling that logs at WARNING when exceeded, and make the stable
   tool-loop base cached / not-re-sent across **all** providers (§4.3).

**Non-goal / guardrail:** none of these may cause a wrong or collapsed
investigation. Per the soundness guarantees (NO INCORRECT CONCLUSION, NO
COLLAPSE UNDER PRESSURE), goal 2
was validated by a sim/playbook eval (no conclusion regression) and is safe by
construction via its tool-availability gate (§4.2) before becoming the standing
behavior.

## 4. Strategy

Most of the machinery already exists; this is largely *enable + wire*, not
greenfield.

### 4.1 The per-call jar (goal 1) — the allocator is the only assembly path

The allocator (`context_builder.assembly._allocate_sections`,
`templates.assembly._assemble_allocated`) is now the **single** prompt-assembly path — the
obsolete first-draft ("legacy") char-based assembly and its
`PROMPT_ALLOCATOR_ENABLED` / `PROMPT_ALLOCATOR_SHADOW` gate flags have been
deleted (pre-production system, no users, no backward-compat). Two dormant defects
were fixed as part of collapsing to it (two others listed in earlier drafts were
already fixed on `main`):

- **Journal truncation kept the wrong end** — `_truncate_to` defaulted to
  `keep="head"`, dropping the *newest* entries. The journal is recency-ordered
  anti-amnesia memory → now `keep="tail"` (rank-ordered sections keep head).
- **conversation_history uncapped at priority #2** (`cap=section_budget`) could
  starve the lower-priority journal / KB / hypotheses. Now bounded by
  `PROMPT_CONVERSATION_HISTORY_MAX_TOKENS` (default 8000).

Both are covered by bite-verified regression tests.

### 4.2 DA-turn evidence = index + stub (goal 2) — the biggest single lever

**Status: implemented, validated, standing behavior (no flag).** In a
directed-analysis turn *with tools available*, historical evidence renders as its
addressable stub + `search_map` only (`_render_orphan_file_block(summary_only=…)`
and the elision in `_fill_to_search`), dropping the `file_extract` body with a marked
`elided="directed_analysis"` note (INV-4). The current-turn upload always keeps its
full extract (freshness / INV-EC-1) — it has no `Evidence` row yet, so it renders
through the current-turn orphan floor, which does not elide; there is no carve-out
in the evidence tiers, and the one that used to sit there was unreachable and was
deleted in #1603. TRIAGE turns are unchanged (triage answers *from* the structural
index).

**Gated on the given tool set, not a flag.** The elision is only sound when
`search_file` will actually run — otherwise a tool-less / tool-incapable turn is
stranded with a stub pointing at an uncallable tool. So the condition is
`processing_mode == "directed_analysis" AND "search_file" in given_tools`, where
`given_tools` is the turn's given set (#1939; prompt-assembly-architecture.md §2.2):
the names `StructuredOutputGenerator.given_tools()` reads off the tool loop's schemas
when the provider can call tools, `NO_TOOLS` on a single-shot or tool-less turn. It is
threaded through `get_prompt_for_case` → `build_investigation_context` →
`_build_evidence_context`.

**Measured effect (offline A/B, deterministic):** the historical evidence block
drops **87–93%** — e.g. ~1,655 → 118 tokens for one file, and the whole block from
its ~5K budget cap to ~0.5K when several historical files are present (the saving
plateaus at ~4.6K tokens because OFF is already capped by the evidence budget). A
tool-less build keeps the full extract (safety verified). A playbook-S9 eval showed
**no conclusion regression**: search turns stay grounded because the agent uses
`search_file` to recover specifics.

### 4.3 Per-turn budget + cross-provider base caching (goal 3)

- **Two per-call caps, both structural; the ceiling is a metered net (#611,
  #614).** The loop makes `MAX_TOOL_ITERATIONS + 1` calls (iterations
  `0..MAX_TOOL_ITERATIONS-1` may call tools, the last is schema-only), and
  `_resolve_tool_loop_budget` returns two caps, because they bound different
  things:

  ```
  soft = PROMPT_TARGET_TOKENS + PROMPT_TOOL_OBSERVATION_MAX_TOKENS    messages alone
       = 32,000 + 16,000 = 48,000            (shipped defaults)
  hard = context window − max(that call's max_tokens, response reserve), when known
                                             messages + that call's tools= payload
  ```

  - **The soft cap is a size/cost target on `messages` alone** — the pre-#614
    rule, unchanged. The `tools=` payload is not counted against it, so where no
    window is known (an uncurated model) or the window is far above it
    (Gemini's 1M), the loop elides exactly what it did before #614.
  - **The hard cap is the window, completion included.** When the resolver
    knows the window — the receiving model in the registry or
    `MODEL_CONTEXT_WINDOWS`: a dedicated DA model, or without one the route the
    engine asks the router for (#3418) — `messages` plus the `tools=` payload of that call
    must fit what the window leaves beside the completion the call asks for: its
    own `max_tokens`, or the registry's response reserve if that is larger. The
    loop asks for 8,000 against a default reserve of 6,000, and a truncation
    retry doubles it to 16,000, so the reserve alone let a 32,768-token window
    be sent 26,408 prompt tokens plus an 8,000-token completion (vLLM rejects
    that). The retry's prompt is bounded again for its raised cap, and refused
    if even the head cannot fit beside it. The payload differs by iteration: all
    tools on the tool iterations, the schema tool alone on the last. No request
    goes out whose *estimated* prompt plus requested completion exceeds a known
    window; one that would is refused before it is sent. Measured after
    #3711 (cl100k, strict form), the schema tool is 1,005 (`TerminalResponse`),
    2,407 (`InquiryResponse`) and 13,021 (`InvestigationResponse`, which every
    investigating stage sends). Measured on 2026-12-29 at commit c0cf23b79, the
    six investigation tools the DA registry can hold are 1,179 (`web_search` among them is 121) — not the ~2,400 an earlier
    measurement quoted.
  - **The head is fitted to the window before the first call**
    (`_fit_tool_loop_base`). The base task arrives assembled for the route the
    engine asks the router for (`prompt_sizing_identity`, #3418), which without
    a DA provider is also the loop's receiver. Only a known window can reject
    it, so only a known window is checked: the head must
    fit it beside the first attempt's completion, the largest `tools=` payload,
    the DA system instruction and the elision marker. A dedicated DA model with a
    smaller window can break that. With the window unknown, or when the head
    fits, the base is sent as assembled, exactly as before #614 — the soft cap
    governs observation elision, not the base, and shrinking the base to it
    would send less case context to buy observation room nobody was short of.
    When it does not fit, the base is **re-assembled for the receiving
    model** through the same allocator (`get_prompt_for_case(target_tokens=…)`):
    sections drop by the allocator's own priority order, below its floor it takes
    the minimal `FALLBACK_*` prompt, and the rebuilt text is redacted like the
    original. If even that cannot fit, the loop is refused before anything is
    sent and the turn takes the non-tool path through the router the original
    base was sized for. The investigation template alone is 24,676 cl100k
    tokens with no tools and 25,751 with every tool (2026-12-13), so a
    re-assembly with less than about 27,000 tokens of room lands on the
    fallback prompt. Whether the loop should run on that minimal prompt at all,
    rather than hand the turn to the chat model with the full base, is an open
    question. On a default deployment nothing is re-assembled.
  - **Every call is bounded** (`_bound_tool_loop_messages`): the oldest tool
    exchanges are elided until both caps hold.
  - **Estimated tokens.** Both count with `estimate_tokens` for the loop's
    receiving provider and model (through the router, the route the engine asks
    it for, #3418) — the `tools=` payload over the JSON it is sent as. Gemini,
    local and the other providers with no local tokenizer fall back to
    `len // 4`, which read 1.51× and 1.65×
    under cl100k on two log files from the dev evidence store. The runtime
    context-length recovery
    ([`prompt-token-budget-allocation.md`](./prompt-token-budget-allocation.md)
    §7.1) remains the net for a request whose real size the estimate missed.

  `PROMPT_TURN_TOKEN_CEILING` (150,000 default, formerly a hard-coded abort) is
  a separate, **metered** net. After each non-final call it compares the turn's
  `spend_weighted_tokens` — real provider tokens of every metered call in the
  turn: messages, tools payload, output, truncation retries, fallback attempts,
  and LLM calls made by tools (`deep_analysis`, `case_evidence_search` synthesis) or earlier in
  the turn — and once over, every remaining iteration is schema-only. It can
  change the loop only when crossed within the first `MAX_TOOL_ITERATIONS - 1`
  calls (after that, the next iteration is final anyway), i.e. when those three
  calls average more than 50,000 each with defaults.

  **The soft cap does not rule that out.** It bounds messages only; the tools
  payload rides on top of it, bounded only by the window. An uncached turn with
  a full-size base and the Diagnosis schema meters about
  `3 × (32,000 + 1,415 + 13,905 + 1,179) ≈ 145,500` for the base, the system
  instruction and the tools alone (same date and commit); the
  observation allowance (up to 16,000 per call once tools have run), the
  outputs, or a `len // 4` undercount of the base carries it past 150,000, and
  the ceiling removes the last tool round. What keeps it out of normal turns is
  prefix caching: where the provider serves the repeated system + tools + base
  prefix from its prompt cache on calls after the first, that prefix counts at
  0.25. Whether the ceiling *should* be able to bite on an uncached normal turn
  is an open design question, not settled here. `TestToolLoopSpendBound` pins
  the caps against `_resolve_tool_loop_budget` and the ceiling's crossing
  semantics on the metered measure; `TestToolLoopBoundSplitsSoftAndHardCaps` and
  `TestToolLoopBaseFitsTheReceivingModel` pin what each cap counts, including
  that a default deployment elides exactly what it did before #614.

  **Raising `PROMPT_TARGET_TOKENS` or `PROMPT_TOOL_OBSERVATION_MAX_TOKENS` moves
  metered spend toward the ceiling — raise the ceiling with them.** A dedicated
  DA model with a smaller window can only lower what a call sends.
  - **Both guards compare a *cost-weighted* spend, not raw tokens.** The measure
    is `spend_weighted_tokens = input + output + cache_write + 0.25 × cache_read`:
    cache reads are real bytes in the window but billed at a fraction (~0.1× on
    Anthropic, ~0.25–0.5× on OpenAI), so they are down-weighted. Weighting on raw
    bytes would trip a cheap, heavily-cached tool loop; weighting on cost keeps
    the abort motivated by spend. `cache_write` (~1.25×) is counted in full.
- **Soft budget (implemented).** `PROMPT_TURN_TOKEN_BUDGET` (default 100K):
  when a turn crosses it an end-of-turn WARNING (`turn_token_budget_exceeded`)
  logs the call breakdown. Observational only — no behavior change — so
  high-spend turns are surfaced without truncating a legitimately deep turn.
- **When to revisit the net — and what is observable today.** Revisit if turns
  run close to the ceiling, or if a change raises metered per-call spend (a
  larger default target or observation allowance, a larger response schema, or
  a new tool that makes its own LLM calls). Per-turn spend is observable **only
  as log lines**, not as a metric: the INFO `turn_token_spend` line (every turn,
  with `spend_weighted_tokens`), the WARNING `turn_token_budget_exceeded` line,
  and the ceiling's own WARNING ("Turn spend (…) exceeded ceiling"). The
  Prometheus counters (`llm_call_tokens` and the cost counters) are per call and
  carry no turn or case label, so "turns approaching the ceiling" cannot be
  alerted on from metrics — it is answered by reading the `turn_token_spend`
  lines (e.g. with `token_spend_watch.py`, see the cost-observability doc
  below). Making it alertable would take a per-turn histogram of
  `spend_weighted_tokens`, observed where `turn_token_spend` is logged.
- **Tool-loop re-send is the dominant cost, and prefix caching is now the lever
  in play.** On playbook S9 the tool loop re-sends the *growing* message history
  (base + accumulated tool calls/results) on every iteration, so per-turn cost
  scales with iteration count, not base size (the §4.2 base shrink is real but
  ~10% of a tool-heavy turn). Provider **prompt caching** now absorbs most of that
  re-send: OpenAI automatic prefix caching (nonzero `cache_read`, no separate
  `cache_write`, observed live) and Anthropic explicit `cache_control` (a
  `cache_write`, then `cache_read` on reuse). Until the rolling breakpoint on
  the request's last block, Anthropic's breakpoints stopped at the durable
  prefix, so its re-send of this turn's case and the tool results was paid in
  full on every iteration ([prompt-assembly-architecture.md §3.3](./prompt-assembly-architecture.md#33-durable-prefix-and-the-cache-boundary-613)). The
  cost-weighting above exists precisely so these cached re-sends register at their
  true (discounted) cost. The cross-turn win — segregating the durable prefix
  from the per-turn tail so consecutive turns reuse the standing instructions
  from the cache (strategy 1) — landed in #613: see
  [prompt-assembly-architecture.md §3.3](./prompt-assembly-architecture.md#33-durable-prefix-and-the-cache-boundary-613).

### 4.4 Instrument-gap fixes (found during measurement — now resolved)

Two gaps surfaced while measuring the per-turn `turn_token_spend` tracker; both
are now fixed on `main`:

- **Extra fields never rendered.** `turn_token_spend` logs via
  `logger.info("turn_token_spend", extra={...})`, but the stdlib logging path
  rendered only `%(message)s`, dropping every `extra` field. Fixed by routing all
  logs through a single `structlog.stdlib.ProcessorFormatter` that lifts a
  record's `extra` (`lift_record_extra`, + `PositionalArgumentsFormatter`), so
  stdlib `extra={...}` fields render as JSON facility-wide, not just for the
  token log. `turn_token_spend` now also
  emits `spend_weighted_tokens` (the guard measure) alongside the raw buckets.
- **Models served were unpriced.** `pricing.py` had no entry for the models
  actually served, so `estimated_cost_usd = 0` and every call was flagged
  `unpriced`. The default models are now priced — `gpt-4.1-mini` (OpenAI) and
  `claude-sonnet-4-5` (Anthropic); any remaining unpriced `(provider, model)`
  (e.g. a fireworks `minimax-m3`) is still surfaced via `unpriced_calls` rather
  than silently counted as free, so cost under-reporting stays visible.

See [`../../operations/monitoring/llm-cost-observability.md`](../../operations/monitoring/llm-cost-observability.md)
for the full metering surface (Prometheus counters, structured logs, Opik spans).

## 5. Rollout & acceptance — outcome

The allocator is the single assembly path (§4.1), covered by the full investigation
unit + integration suite. The DA index+stub (§4.2) was validated and is now the
standing tool-gated behavior (flag removed):

1. **A/B measurement (done).** The per-turn LLM A/B was confounded by tool-loop
   call-count variance, so the evidence-block delta was measured *offline* and
   deterministically: 87–93% reduction, plateauing at ~4.6K tokens (OFF is capped
   by the evidence budget). Tool-less builds keep the full extract.
2. **Eval (done).** Playbook S9 with the elision on showed no conclusion
   regression — search turns stay grounded (the agent recovers specifics via
   `search_file`); the current-turn floor (INV-1) holds.
3. **Flag collapsed.** With 1 + 2 passing and the tool-availability gate making it
   safe-by-construction, `DA_EVIDENCE_INDEX_ONLY` was removed — the elision is the
   behavior, not an option (same no-dead-flags principle that retired the allocator
   gate). `PROMPT_TURN_TOKEN_BUDGET` remains an operator-tunable observability knob,
   not a behavior gate.

## 6. Effect — measured, and where the real prize is

The §4.2 evidence shrink is real and safe but **modest relative to per-turn spend**:
~4.6K tokens off a base that, on tool-heavy turns, is re-sent 3–4× and swamped by
accumulated tool results (per-turn totals 115K–240K on S9). The measurement’s main
lesson is the §4.3 course correction: **the tool-loop re-send is the dominant cost
and the next lever.** Do not treat §4.2 as the finish line — it is one contributor;
the large win is in not re-paying for the stable prefix every tool iteration.

## 7. What the fixed instructions cost

This sizes a later trim (#3643) and proposes none. Tokens are tiktoken
`cl100k_base` counts of the template text at `370d33a82`, before its slots are
filled, with no tools given; a second figure is with every tool. The MITIGATION,
TREATMENT and chain-emission rows, and where the cause rules are sent, are as
after #3711. §4.3's figures
are from an earlier date, and
[`prompt-token-budget-allocation.md`](./prompt-token-budget-allocation.md) §7
counts by `len // 4`. `get_prompt_for_case` (`templates/assembly.py`) decides
which part is sent. INQUIRY and terminal prompts are not sized here.

`INVESTIGATION_BASE` is the main investigating template. When it is sent it is
sent whole, with the stage's instructions in its last slot before the case; in
`knowledge_query` or `agent_meta` mode that mode's instructions take the stage's
place. Some turns of an INVESTIGATING case do not carry it: one on the fallback
prompt ([Prompt Token Budget Allocation §7](./prompt-token-budget-allocation.md)),
and one answered out of band (`_handle_out_of_band`). Out-of-band triage
(`OutOfBandTriage`) takes every message classified `agent_meta` it is given, so
such a question reaches the template only when triage does not run, for example
while an offer to resolve or close the case is open. In either mode, a turn that
delivers evidence runs as directed analysis instead (`attachment_reroute`).

In the table "turn" means a turn that carries the main template. A bold row is
one part. The plain rows under it are pieces of that part, already in its count,
and not a full split of it.

| Part | Tokens | Applies | Sent when it does not apply |
|---|---|---|---|
| **`INVESTIGATION_BASE`** | 10,041 | every turn | — |
| `_FOLLOW_UP_SUGGESTIONS_BLOCK` | 1,440 | every turn | — |
| Evidence classification, step 3 (re-check after a fix) | 974 | once a fix or a mitigation is carried out | Yes, in every stage and mode |
| `_PROMPT_FENCE_RULE` | 773 | every turn | — |
| `_ROOT_CAUSE_TEST_BLOCK` | 738 | when a cause is judged or a fix is proposed | Yes, in every stage and mode |
| `_EXCLUSION_GROUNDS_BLOCK` | 550 | when a competing cause is weighed or the user questions a conclusion | Yes, in every stage and mode |
| `_CHAT_DATA_BLOCK` | 455 | when the message holds system output or reports the system's state | Yes, in every stage and mode |
| PROACTIVE BLOCKER DETECTION | 182 | when evidence is unusable | Yes, in every stage and mode |
| PAGE CAPTURES | 136 | when the case holds a page capture | Yes, in every stage and mode |
| **`evidence_grounding_block`** | 1,920 / 2,239 | turns that work the case | No: the two question modes get only its `_OBSERVATION_TIME_BLOCK` (617) |
| **`_DIAGNOSTIC_REASONING_BLOCK`** | 366 | turns that work the case | No |
| **`rca_diagnosis_block`** | 7,618 / 7,928 | DIAGNOSIS | No |
| `_EVIDENCE_NEEDS_LIFECYCLE_BLOCK` (also in the MITIGATION and TREATMENT instructions) | 1,335 | every stage | — |
| Propose Solution (progression step 4) | 992 | once there is relief or a fix to propose | Yes, on earlier DIAGNOSIS turns |
| `_URGENCY_RECOGNITION_BLOCK` | 723 | once the problem is verified and is hurting users now | Yes, on other DIAGNOSIS turns |
| Runbook Causes, attribution and conflicts | 662 | when a runbook was retrieved | Yes, on other DIAGNOSIS turns |
| `_HYPOTHESIS_EVIDENCE_ORDERING_BLOCK` (296; also in MITIGATION and TREATMENT while cause work is live) and `_EVIDENCE_NEEDS_RCA_POOL_EVAL_BLOCK` | 571 | once the symptom is verified | Yes, before it is |
| Compliance detection | 343 | once a fix is proposed | Yes, on earlier DIAGNOSIS turns |
| **`_CHAIN_EMISSION_BLOCK`** | 2,171 | DIAGNOSIS, once the symptom is verified; MITIGATION and TREATMENT while cause work is live | Yes, before it is |
| **`zone_1_procedure`** | 453 / 591 | DIAGNOSIS, until the symptom is verified | No, unless the case record cannot be read |
| **`mitigation_instructions`** | 3,774 / 3,786 | MITIGATION | No |
| **`treatment_instructions`** | 6,166 / 6,183 | TREATMENT | No |
| Failure path (extended diagnosis) | 886 | when the fix failed | Yes, on other TREATMENT turns |
| **`knowledge_query_instructions`** | 86 / 140 | a knowledge question that reaches this template | No |
| **`AGENT_META_INSTRUCTIONS`** | 1,159 | a question about FaultMaven that reaches this template | No |
