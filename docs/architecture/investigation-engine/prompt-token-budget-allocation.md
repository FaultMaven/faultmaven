# Prompt Context Management & Token-Budget Allocation

> **Status: IMPLEMENTED — the allocator is the only prompt-assembly path.**
>
> The token-budget number (`PROMPT_TARGET_TOKENS`), the model context-window
> registry, and the **allocation + compaction** described here are all live. The
> earlier char-based first-draft assembly and the `PROMPT_ALLOCATOR_ENABLED` /
> `PROMPT_ALLOCATOR_SHADOW` rollout flags have been removed — every prompt is
> assembled through this allocator.
>
> **Authoritative source:**
> `faultmaven/core/investigation/prompts/context_builder/`
> (`build_investigation_context` in `__init__.py`, `TokenBudget` in `budget.py`) and
> `faultmaven/core/investigation/prompts/templates/assembly.py` (`get_prompt_for_case`,
> `_budgeted_prompt`).
>
> **Related docs:**
>
> - Budget number + model registry: [`prompt-assembly-architecture.md` §6](./prompt-assembly-architecture.md)
> - Evidence block (the largest variable section): [`evidence-context-assembly.md`](./evidence-context-assembly.md)
> - Token counting util: [`../../development/token-estimation.md`](../../development/token-estimation.md)

---

## 1. The systemic problem: the budget does not reconcile

`PROMPT_TARGET_TOKENS` is meant to be a single jar — the whole assembled prompt
must fit inside it. Today the prompt is poured into that jar by several
independent mechanisms that do not share a unit, do not sum to the jar, and
shrink on the wrong signal. These are facets of one systemic issue in how
context is managed:

| Concern | Role | Current limitation |
|---|---|---|
| **Measurement** | the measuring cup | sections are measured in **characters** (`len(text)`, 4≈1 token), not real tokens, and inconsistently across sections. |
| **Aggregation** | the addition | every section is capped **independently**; nothing sums them against the jar. The one budget number is even applied **twice, in two units** (below). |
| **Compaction** | the shrink-to-fit lever | history compaction triggers on **turn count** (`current_turn > 15`), not on token pressure or the budget. |
| **Overflow** | the safety net | the graceful "minimal prompt" fallback is **unreachable** (defined but never called). |

### 1.1 Concrete illustration (target = 32K)

```text
System template (instructions/blocks)  ~17.7K tokens  ← NOT counted against anything
Evidence block        0.6 × 32K = ~19K tokens         ← its OWN budget, computed in chars×4
Conversation history  turn-based, ~2–8K               ← compacts on turn count, not tokens
KB results            5 × 800 chars ≈ ~1K
Hypotheses + journal  unbounded                        ← journal "always included in full"
                      ─────────────────────────
SUM:  never computed.  Lands near 32K by luck on the default model, not by design.
```

Two precise reconciliation failures:

1. **The budget number is used twice, two different ways.** The evidence block
   sizes itself as `0.6 × target × 4` *chars* (`_effective_evidence_char_budget`);
   separately `build_investigation_context` runs a `TokenBudget(target)` over the
   sections. Two budgets off the same number, different units, neither aware of
   the other or of the template.
2. **The template is never in the jar.** `PROMPT_TARGET_TOKENS` is defined as the
   *whole* prompt, but only the dynamic sections are budgeted to it; the fixed
   template (~17.7K then, ~26K now: §7) is added afterward, so the real prompt is `target + template`.
   On big-window models the model's hard limit is far higher (e.g. 192K), so this
   overshoot is never caught — silent and permanent.

### 1.2 Compaction is decoupled from the budget

| Mechanism | Trigger | Tied to the budget? |
|---|---|---|
| History: verbatim vs summarized | `HISTORY_VERBATIM_TURNS=3` / `HISTORY_SUMMARY_MAX_TURNS=7` (turns) | ❌ |
| History → compact state summary | `current_turn > STATE_SUMMARY_TURN_THRESHOLD (15)` (turns) | ❌ |
| Agent-response truncation | `HISTORY_AGENT_TRUNCATE_THRESHOLD=600`, the newest reply `LATEST_REPLY_MAX_CHARS=4000` (fixed chars) | ❌ |
| State-summary evidence digest | `8 × 180` (fixed chars) | ❌ |
| Evidence sliding window | `0.6 × target × 4` chars | ⚠️ yes, but double-budgeted + char-based |
| Investigation journal | none — "always in full", unbounded | ❌ (latent overflow on long cases) |

Consequence: raising the budget to 64K does **not** keep more history (still
collapses at turn 15, wasting headroom); lowering it to 8K (local) does **not**
compact sooner (stays verbose to turn 15, overflowing). The budget and the
compaction are unaware of each other.

---

## 2. Principles

1. **One number, one jar.** The budget bounds the **whole** assembled prompt
   (template + every section).
2. **One allocator, top-down.** A single component reserves the fixed parts,
   computes what's left, and divides it across the variable sections. No section
   budgets itself independently.
3. **Token-native accounting, cheap selection.** The *authoritative* total and
   the overflow check are measured in real tokens (`estimate_tokens`). To bound
   latency, a section may *select* its compaction level with a cheap
   char→token proxy; the assembled total is then verified in real tokens (§8).
4. **Compaction is budget allocation.** A section that exceeds its sub-budget is
   *compacted to fit* — by budget pressure, not by turn count. Compaction
   degrades gracefully (summarize/elide with a marker), it never crudely
   tail-truncates load-bearing content.
5. **Invariants over luck.** The current-turn upload floor and the reserved
   blocks are guaranteed by the allocator's structure, not by how much budget a
   section happens to win (§5).
6. **Backstop, not primary.** Trimming inside the jar is the normal path; the
   minimal-prompt fallback fires when the budget is exhausted *either* by
   exceeding the model's hard limit *or* by starvation below a minimum-viable
   floor (§7).

### 2.1 Composition rules

What a prompt rule may assume about a section that can lose content. There are
two kinds:

- **Sections that can be cut.** The variable sections (§5) lose content to the
  other sections' share of the budget, and to their own caps: evidence,
  conversation, narrative journal, runbooks, tool results and entity highlights.
- **Reserved sections** (§6). One is never cut for another section's share, but it
  may still drop, shorten or only count content past a cap of its own. Examples
  are the standing facts, the causal graph and `<user_changes>`. The working
  conclusion, the needs and the user's message also give way before the fallback
  (§7). Check a rule that reads a reserved section against that block's own
  renderer.

Each rule is stated here only; other documents point here.

1. **A fact a prompt rule depends on must not have a section that can be cut as
   its only home.** *Partly built:* for journal entries
   ([Investigation Journal](./investigation-journal.md), "Durable facts are
   typed"). The audit below lists the prompt rules found to break it.
2. **Every file the user sent has at least a stub in the evidence section, on
   every step:** its turn, its id and whether it is shown. The stub uses the
   section's own shortening, with room set aside as the omission marker's is.
   Past a bound some share one line, never dropped. *Partly built.* In the main
   prompt:
   - *This turn's files:* up to the head limit (§7) each is shown, in full or as a
     stub; past it they are counted in the omission marker, which names some by id.
   - *Earlier files* (#3683): each is named by a row that cites it, by its own block
     or by a name line, or is counted in one grouped line that gives their number
     and their first and last turn
     ([Evidence Context Assembly §2.2](./evidence-context-assembly.md)), or, where that
     line does not fit, in the omission marker (§2.3 there). Naming every
     file has the first claim: that line's room is set aside only when a file is left
     out, and before the rows, so on such a step it can displace a row summary, which
     the omission marker counts
     ([the accepted limit](./evidence-context-assembly.md), §2.3).

   Not built: in three places a named file shows no turn: a file with a real
   filename shown as a block, a row on a directed-analysis step with
   `search_file`, and the rows of a section too tight for their turn attributes.
   Three kinds of file are still left out: one with no usable index
   (`structural_index_is_searchable`) and no row citing it is neither shown nor
   counted; one of this turn's past the head limit may be counted only; and the
   fallback prompt (`_fallback_stub_block`) gives at most three of this turn's
   files a stub, whatever their index, and neither shows nor counts the rest.
3. **A file named but not shown is never called missing.** This extends the
   `UNSEEN TEXT` rule, in one place. With tools the model fetches it. Without,
   the reply says it was received, and may ask for the part it needs. When the user
   says that a new run printed the same, the reply works from the listed file. It asks
   when it is unsure which file is meant, and may ask for a new run, with the reason.
   Which earlier file the user's message points to, and its claim on the room, is not
   decided here (#3643, stage 5). After a failed fix without output the reply asks for
   the re-check, except that it leaves the request to the engine when the user's message
   reports the state without data. The engine asks for an output when the model names one
   in `system_state_report`, within its bound on the requests that wait
   ([§5.3.1](./evidence-driven-investigation-framework.md#531-the-chat-data-offer)): on
   nine test turns where the user said that an output was the same, none of 80 replies
   named one (#3697).
   *Built* for the main prompt (#3683): `unseen_text_rule` carries it as
   `LISTED FILES`, which governs every ask for data in the reply; the texts in the
   audit table name it where they can. *Not built* for the fallback prompt, which
   carries neither.
4. **The 0.6 evidence cap's reason (§5.1) covers steps that have the tools it
   pushes toward.** *Built* (#3737). On a step given no tool that searches a file
   (`EVIDENCE_SEARCH_TOOLS`) the evidence section also takes the room that no other
   section uses, because what such a step is not shown is out of its reach. How, and
   the one such step that does not: §7, "The files' room". A step given such a tool
   keeps the cap as it is.

**Audit of the prompt rules** (at `370d33a82`; the rows on evidence brought up to
date with #3683). It was made by searching the
strings in `prompts/templates/`, `prompts/context_builder/` and
`milestone_engine/tool_messages.py` for instructions to ask, to check, or not to
repeat or re-propose, and reading the ones that depend on a section that can lose
content. A rule worded another way can have been missed. A rule **fails** when it
treats absence from such a section as a fact about the user or the case. **Holds by
`LISTED FILES`** means that the rule reads the list of files, which accounts for every
earlier file with a usable index or a row (rule 2), and asks as that statement says.

| Prompt rule | Reads | Verdict |
|---|---|---|
| "ALREADY PROVIDED": "look for it among the listed files", "If none can be it, say what you have and ask for it" (`INVESTIGATION_BASE`) | evidence | Holds by `LISTED FILES` |
| "Summaries stay when a file's text does not fit" (`INVESTIGATION_BASE`) | evidence | Holds while every row's summary fits; rows that do not are counted in the omission marker |
| Next data point: "Otherwise ask the user for it as LISTED FILES says" (`evidence_grounding_block`) and "Ask the user for it, as LISTED FILES says" (`next_data_point_fetch`), both without search tools | evidence | Holds by `LISTED FILES` |
| Data not sent: "For data never sent" (`_DATA_NEVER_SENT`), "ASK the user for data they have not sent" (`_GROUNDING_FORBIDDEN_REST`), "When the user has sent no relevant evidence" (`_DIAGNOSTIC_REASONING_BLOCK`), "data never sent is neither a revision nor a false alarm — ask for the data" (`_get_diagnosis_focus_emphasis`), "If a sent file is itself corrupted, incomplete or unusable" and "what specific unsent data or input would unblock you" (`INVESTIGATION_BASE`) | evidence | Holds by `LISTED FILES` |
| The omission marker: "received but not shown this turn: see LISTED FILES" (`_omitted_marker`, without `search_file`) | evidence | Holds: it counts rows and this turn's files. The engine's own inferences, which nobody sent, have their own count |
| "Nothing received: What data can you share?" (`INQUIRY_TEMPLATE`) | evidence | Holds by `LISTED FILES` |
| Symptom and cause: "look in `<evidence_collected>` … (or ask the user, as LISTED FILES says)" (`_symptom_signature_step`, without `search_file`); "ask as LISTED FILES says, naming the exact file, window and command" (`_search_strategy`), "asked for the same way" (`_zone_searches`), without search tools | evidence | Holds by `LISTED FILES` |
| Changes: "look in `<evidence_collected>` for changes" (`_timeline_anchor`, without `search_file`), then "When no change on the failing path turns up — ask as LISTED FILES says" (`rca_diagnosis_block`) | evidence | Holds by `LISTED FILES` |
| "When nothing on record excludes a competitor, leave it open and ask for the check that would settle it, as LISTED FILES says" (`_EXCLUSION_GROUNDS_BLOCK`); "Identify data the new hypothesis requires that neither the pool nor a listed file covers" (`_EVIDENCE_NEEDS_RCA_POOL_EVAL_BLOCK`) | evidence | Holds by `LISTED FILES` |
| After a fix: "No evidence sent yet: name the output of the post-fix checks", "ask for the re-check instead" when a fix failed with no submitted output showing it (`treatment_instructions`) | evidence, `<fix_verification>` | The first holds: the engine asks, for an output named in `system_state_report`, within its bound on the requests that wait (`mint_chat_data_offer`, `core/investigation/chat_data.py`). The second holds by `LISTED FILES`, which lets the reply ask for a new run; when the user's message reports the state without data, the reply leaves the request to the engine (`_CHAT_DATA_BLOCK`) |
| The raw lines: `<search_map>` "FIRST", then the raw lines "only when the search_map can't answer" (`evidence_grounding_block`); "If you need specific patterns" (`_specific_patterns`) | evidence, inside an item | With `search_file` holds: the model searches the file. Without it holds by `LISTED FILES`: the reply says the file is here and asks for the lines |
| `UNSEEN TEXT` and `LISTED FILES` (`unseen_text_rule`) | evidence | Holds (rule 3) |
| "User implies new data … ask for it, as LISTED FILES says, unless they say it printed the same, or the message itself holds the output or reports the state" (`INVESTIGATION_BASE`); "they submitted no data showing it this turn" (`_CHAT_DATA_BLOCK`) | this turn's files and message; the first exception reads evidence | The first exception holds by `LISTED FILES`, the others read this turn's message. The rest holds for a file shown, or counted as this turn's. **Fails** for one that is neither (rule 2) |
| "do not repeat the request", "repeat the ruled-out step" (`INVESTIGATION_BASE`); "Asking again for something the user has already declined" (`_EVIDENCE_NEEDS_LIFECYCLE_BLOCK`); "Do NOT repeat a previous approach without new input" (`treatment_instructions`); "If they ask again after you have answered" (`_EXCLUSION_GROUNDS_BLOCK`) | conversation | **Fails after a cut,** unless a standing fact still shown records it, or `<user_changes>` still shows it as an action the user reported carrying out |
| "since the last change to the system … was asked to submit that output and has not" (`_CHAT_DATA_BLOCK`) | conversation | **Fails after a cut,** by design (#3697): asking again for an old request is right, and the engine bounds how many wait |
| Ask once: "at most once in total per outside operator", "ask once what access they have" (`_EVIDENCE_NEEDS_LIFECYCLE_BLOCK`); "ask once how it was issued or set" (`_ROOT_CAUSE_TEST_BLOCK`); "Ask once what drives that mechanism" (`HOLD_ASK_ONCE_EXIT`, in the graph's notes) | conversation | **Fails after a cut,** unless a need or a standing fact still shown records it |
| "for an offer awaiting an answer read the conversation, `<standing_facts>`, the journal and the milestones" (`_URGENCY_RECOGNITION_BLOCK`) | conversation, journal | **Fails after a cut,** when `<pending_action>` shows another action and no standing fact still shown records the offer |
| A dismissed problem: "do not re-propose it"; a declined investigation: "Do NOT re-propose investigation in subsequent turns" (`INQUIRY_TEMPLATE`) | conversation | **Fails after a cut:** `<inquiry_state>` records neither |
| The once-per-case change question (`rca_diagnosis_block`) | conversation, standing facts | Holds: a cut marker is never grounds to ask |
| "Never request a check a journal blocker names" (`_EVIDENCE_NEEDS_LIFECYCLE_BLOCK`) | standing facts | **Fails past the journal cap,** which leaves out the oldest entries |
| How often a need was asked, and "list every outstanding need" (`_EVIDENCE_NEEDS_LIFECYCLE_BLOCK`) | evidence needs | **Fails** for a need the block leaves out: it keeps at most its id, without its text or its count. For a need asked too often the engine itself drops the repeated EVIDENCE suggestion (`is_ask_exhausted`), but not an ask written in the reply |
| "reference these ids, do not re-emit" (`_graph_lines`); "Never re-state a node already in the graph" (`_CHAIN_EMISSION_BLOCK`); "Every active hypothesis refuted … ask whether the evidence is accurate and complete" (`rca_diagnosis_block`) | causal graph | **Fails past its cap:** lines left out are counted, not shown |
| "Any other alternative is not excluded: name the check that would settle it" (`exclusions_reminder_parts`) | named exclusions | **Fails past its cap** (`MAX_NAMED_EXCLUSIONS`) for a refuted cause the prompt lists nowhere else, as in the fallback prompt: it is counted, not shown |
| "Re-check the data behind each one" (`_EVIDENCE_NEEDS_REVERIFICATION_ADDENDUM`) | evidence needs, its checklist | Holds: findings past the cap are counted, and nothing is concluded from them |
| "do not re-discover what is recorded" (`INVESTIGATION_BASE`) | journal | Holds: audited in [Investigation Journal](./investigation-journal.md) |
| No relevant runbook: "proceed silently" (`_kb_none`), "proceed without mentioning the knowledge base" (`INQUIRY_TEMPLATE`) | runbooks | Holds: it concludes nothing about the user or the case |
| "No Cause's Indicators match the evidence shown" (`rca_diagnosis_block`) | runbooks, evidence | Holds for evidence. **Fails** for runbooks: the Cause that matches may be one left out |
| "If you proposed a diagnostic command or query in a prior turn" (`INVESTIGATION_BASE`); "Check: prior evidence in the case" (`_READING_DISCIPLINE_BLOCK`); "Ask on Inconsistencies" (`rca_diagnosis_block`); "say when a count or a specific line would need the raw file" (`inquiry_reading_uploaded_files`, without `search_file`); "You MUST read the evidence in `<evidence_collected>`" (`_build_da_system_instruction`, without a file reader) | conversation, evidence | Holds: each acts only on what it can see |

What the rules leave open is in §15.

**Rules for the text.** What the model receives is the whole request: the prompt, the
reply schema, the tool message and the tool definitions. The rules hold for all of it,
and a change is judged on the whole request.

1. **A behaviour is stated in one place.** Other texts point to it.
2. **An instruction gives the purpose and the next step,** not a ban on a result.
   When the model gets something wrong, give it what it lacks.
3. **A text names only the sections, fields and tools that its variant holds.** A
   sentence that needs another is rendered only where that is given (§2.2 of
   [Prompt Assembly](./prompt-assembly-architecture.md) does this for tools).
4. **New text removes what it replaces.**
5. **A reader compares the full renders** before a prompt change goes to a live test:
   `python scripts/compare_prompt_renders.py BASE HEAD OUT_DIR` writes the texts of
   `prompt_variants.py` in full for both commits, and a summary of what differs.

Two tests in `tests/unit/core/investigation/prompts/` hold part of this.
`test_prompt_text_3709.py` checks rule 3 for the fields of the reply schema; its
docstring says which texts it reads, and the passages that break the rule today are
listed in it (#3711). `test_template_size_pin.py` holds a ceiling on the size of each
investigating template and of each reply schema.

---

## 3. Inputs: the resolved budget

The waterfall does **not** start from the raw `PROMPT_TARGET_TOKENS` knob. It
starts from the **resolved** budget for the active provider/model:

```text
resolved_budget = min(PROMPT_TARGET_TOKENS, context_window − response_reserve)
```

`response_reserve` (room for the model's output) is held out of the window
*before* anything else; the small/local-model clamp therefore drives allocation
directly. `response_reserve` is a **per-model field of the window table**
(the model spec file's `context_windows`, e.g. 8K for Claude, 16K for the
1M-window models), with a default for entries that don't specify one; an
operator overrides it with the window. When the window is unknown
(uncurated/local model) there is no clamp — the resolved budget is
`PROMPT_TARGET_TOKENS` and the operator owns fitting it. Throughout this document
"the budget" means `resolved_budget`.

The active provider/model is the model the prompt is sent to, resolved once by
`model_context.prompt_sizing_identity`. The engine sends through the LLM router,
which names no model, so it is the route the engine asks the router for
(`resolve_role(llm, "structured_output")`): the
`STRUCTURED_OUTPUT_PROVIDER` pin and its model, else `CHAT_PROVIDER` and its
base model (#3418). The same pair picks the estimator every count uses. A
health or sticky fallback can land a call on another provider; the
context-length retry (§7.1) is the net there.

A caller may lower it further with `get_prompt_for_case(target_tokens=N)`, which
caps both the fill target and the hard ceiling the backstop (§7) enforces, so the
result fits `N` or is the minimal fallback. The tool loop uses it to re-assemble
the base for the model that receives the loop when the chat-sized base does not
fit that model's known window beside the completion, the system instruction and
the `tools=` payload (#614; see
[`prompt-sizing-optimization.md`](./prompt-sizing-optimization.md) §4.3).

---

## 4. The budget waterfall

```text
resolved_budget                         (§3; e.g. 32K, or clamped lower on a small model)
│
├─ 1. RESERVE (counted first, always present; every item bounded — see §6):
│        system template (skeleton) + identity + core_context + milestones
│        + inquiry_state + pending_action + user_message(bounded) + system_feedback
│        + exclusions + fix_verification (MITIGATION/TREATMENT, own fixed budget)
│        + hypotheses: the causal graph, or a later stage's standing causes
│          with their chain node ids (own fixed budget, ids kept, §6)
│        + evidence_needs: the need and re-check ids (own fixed budget, §6)
│        + standing_facts: the journal's blocker and user_context entries,
│          within the journal cap (§5.2)
│        + CONTINUITY: guaranteed via the conversation section's floor (§6 as-built)
│        + CURRENT-TURN EVIDENCE: every fresh upload present (INV-1; §6 as-built)
│
├─ 2. section_budget = max(0, resolved_budget − reserved)
│        if reserved alone is too large (§6) → starvation backstop (§7)
│
├─ 3. ALLOCATE section_budget across variable sections — PRIORITY-GREEDY with
│      per-section FLOOR + CAP (§5.1), not fixed fractional splits:
│        pass A: give each section (priority order) its floor
│        pass B: distribute the remainder by priority, each up to its cap
│        → underused/absent-section budget flows down to the next priority
│
├─ 4. COMPACT each section to its allotment (§5.2):
│        history:  verbatim → graduated → state-summary → oldest-first elision
│        journal:  the narrative entries, within what the standing facts leave of the
│                  cap: whole entries in keep order (decision/finding/ruled_out, then
│                  milestones, each newest first); [... N entries omitted ...] marker;
│                  a newest-end fragment when no whole entry is kept
│        evidence: current-turn files first, then the fill of earlier
│                  evidence in what they leave (evidence-context-assembly.md §2.2)
│        KB: rank, keep what fits, drop lowest with a marker
│
├─ 5. ASSEMBLE; MEASURE the real assembled total in tokens (§8). As built, steps
│      1–4 run first with the template left out of the reserve, because its size
│      is known only once rendered; when that total passes the target they run
│      again with the template and the margin taken out.
│
└─ 6. BACKSTOP (§7): if total > model HARD limit → trim lowest-priority → if still
         over → minimal FALLBACK_* prompt. (Starvation case handled at step 2.)
```

The **reserve** is non-negotiable; everything else competes for `section_budget`
by priority. What a small or absent section does not use flows down to the next
one in the greedy second pass. Room can still go unused: the evidence cap leaves
it on purpose (§5.1), and the conversation renders one of a few sizes, not the
exact allotment (§5.2). On a step that can search no file, the case's files take it,
except on the answer that has the caller's room too (§2.1, rule 4; §7).

---

## 5. Allocation and compaction

### 5.1 Priority-greedy with floors and caps (not fixed fractions)

Fixed fractional sub-budgets are rejected: they waste budget (evidence takes its
0.6 even when it needs 0.2) and strand the share of absent sections (no
hypotheses in INQUIRY, no evidence early on) — the very "shrink on the wrong
signal" failure §1 sets out to kill, merely relocated.

Instead, each variable section declares a **floor** (a minimum it needs to be
useful at all) and a **cap** (a ceiling so a high-priority section can't hog the
jar). Allocation is two passes over the priority order:

- **Pass A — floors:** grant each section its floor, highest priority first,
  while budget remains. A section whose floor doesn't fit is omitted (with a
  marker), not partially rendered into uselessness.
- **Pass B — greedy remainder, strict-priority sequential:** section #1 grows to
  its cap first, then #2, then #3, … (sequential, **not** proportional).
  Whatever a section doesn't take (because it's small, or absent) flows to the
  next priority.

**Every variable section has a cap** — none is left uncapped, or an uncapped
mid-priority section (e.g. KB results at #4) would consume the entire
remainder in pass B before entity highlights get anything. The caps:

| Section | Cap |
|---|---|
| Evidence | `EVIDENCE_CONTEXT_BUDGET_FRACTION` (× `section_budget`) + `EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM` per item |
| Older conversation | `PROMPT_CONVERSATION_HISTORY_MAX_TOKENS` (8,000), over a render that the history-turn limits (`HISTORY_*`) already bound |
| KB results | `KB_MAX_SOLUTION_CHARS` × top-N |
| Journal | strict ~1.5K-token cap, shared with the reserved standing facts: the narrative journal has what they leave, cut by whole entries in keep order, or to a newest-end fragment (§5.2) — the cap can bind on long or identifier-dense journals |
| Entity highlights | already bounded (per-type limit) |

Most are the "upper bounds" the codebase already has; the few currently-unbounded
sections (the journal)
get an explicit cap so pass B can never let one section starve the rest. Floors
are new and **default to 0** — with continuity
already reserved (§4), pass A is typically a no-op and allocation degenerates to
pure strict-priority greedy fill; a floor is added only if a section proves it is
routinely starved (§15.1).

> **Caps deliberately strand headroom — do not "fix" this.** With a 0.6 evidence
> cap, evidence stops at `0.6 × section_budget` even when budget remains and no
> lower-priority section needs it. That is intentional: prompt tokens are a
> scarce resource budgeted to force the agent onto RAG tools (`search_file`/KB)
> rather than lazy context-dumping (the rationale behind the flat
> `PROMPT_TARGET_TOKENS`). A future maintainer must not relax the cap to "use the
> unused headroom" — that reintroduces context-dumping. Which steps that reason
> covers: §2.1, rule 4.

**Priority order, highest first** (one global order; composes with the existing
stage-specific section loading, which already zeroes irrelevant sections so their
budget redistributes automatically):

1. **Evidence** — its pass-A floor is the current-turn part of the block, up
   to what leaves the conversation its continuity room (§7). The renderer fits
   the block in tokens to the same two bounds (`_evidence_bounds`: the cap, and
   that head limit), so the allocator grants the block whole and its cut of
   evidence runs only as a net, logged as a warning; the historical tiers
   compete for what this turn's files leave ([Evidence Context Assembly §2.1](./evidence-context-assembly.md)).
2. **Older conversation** — turns *beyond* the reserved last exchange. Continuity
   is guaranteed by the reserve (the last user+assistant turn, §4), so this
   variable section carries only the deeper history and needs no separate floor.
3. **Investigation journal** — durable anti-amnesia memory; cut by whole
   entries in keep order, or to a newest-end fragment; strictly capped (§5.2). Placed high *on purpose*: it is high-density,
   low-footprint (~50 tokens/entry; ~1–1.5K for a 50-turn case) and prevents the
   agent from re-treading ruled-out directions. Preserving it
   yields far more reasoning value per token than verbose KB runbook text, so it
   outranks KB. (It is *also* carried in the
   `FALLBACK_*` templates — §7 — so anti-amnesia survives the tight-budget case
   that would otherwise drop it.)
4. **KB results.**
5. **Tool results**, on the prompt of a call that follows the tool loop: the
   non-tool fallback (#3253) and the answer after a gathering step (#3625), no floor, newest
   first and head-cut, after the case's own state, which that call's
   answer updates. For the answer after a gathering step the target rises by
   what they need of `PROMPT_TOOL_OBSERVATION_MAX_TOKENS`, never past the
   model's window, and that room is theirs alone; the other sections are
   sized without it.
6. **Entity highlights** — convenience surface; first to go.

### 5.2 Compaction selects cheaply, renders once

The aim: do **not** render every fidelity level and then measure (it multiplies
per-turn cost). Instead, use a cheap analytic size estimate (char→token) to
**choose** the highest fidelity level that fits the allotment, **render that
level once**, and rely on the token-count of the assembled prompt (§4 step 5) for
the authoritative check. As built, the choice is made from the budget's own count
(§8) of rendered text, and the conversation and this turn's uploads are rendered
in each of their forms.

Per-section policies:

- **Conversation history** — the *older* turns beyond the reserved last exchange
  (§4); highest-fidelity-that-fits: older turns
  summarized → compact state-summary → state-summary with oldest turns elided.
  Turn count may survive only as a cheap pre-filter hint, never as the authority.
  In the graduated history's RECENT TURNS, older assistant replies keep their
  first and last paragraphs (`HISTORY_AGENT_TRUNCATE_THRESHOLD`), but the
  newest quoted reply renders whole, cut only past `LATEST_REPLY_MAX_CHARS`
  (4,000) to its head and tail (fm#2101). When that form does not fit, the
  history with the newest reply smart-truncated is tried before the compact
  one. Durable facts live in typed state, never in the history: the standing
  facts below, the needs (`evidence-needs-design.md` §9.8).
- **Standing facts** (#3413) — the journal's `blocker` and `user_context`
  entries (`STANDING_JOURNAL_TYPES`), rendered as `<standing_facts>`. Each is
  the only record of what it states (a refusal, a check that cannot run here,
  the user's constraints, holds and answers), so the section is **reserved**:
  no other section's claim cuts it. Its bound is the journal cap itself, and it
  is cut by that cap alone: past it, whole entries newest first after the
  journal's `[... N entries omitted ...]` line. No new constant; the measured
  maximum is about 840 tokens a case (dev and replay databases, 2026-12-13).
  The journal is narrative, and a durable fact is typed: the audit is
  `investigation-journal.md` §"Durable facts are typed".
- **Investigation journal** — the narrative entries, capped at what the
  standing facts leave of the journal cap, so the two together stay within
  it (a dropped journal's marker, about a dozen tokens, is charged to the
  margin). A cut keeps whole entries in `journal_keep_order`
  (`context_builder/assembly.py`; `decision`/`finding`/`ruled_out`, then
  milestones, each newest first) up to the first that does not fit, in turn order
  after a `[... N entries omitted ...]` line. The cut keeps no whole entry when
  the first in keep order does not fit (even if a smaller, lower-ranked entry
  would have), or when the recount of the full render pops every entry; the
  newest end of the turn-ordered journal is then kept as a fragment inside
  its element, the delimiters reserved first (`_journal_tail`). An allotment
  too small for any fragment leaves only a marker (INV-4), kept inside the `<investigation_journal>` element so a
  dropped journal never reads as an absent one (#3322). The high-signal types rank first because
  re-treading dead ends is exactly what the journal exists
  to prevent. The allotment can be lower when evidence and conversation take
  the budget first. The fallback prompt's digest
  (`_fallback_journal_digest`) is not under that cap: it keeps the same order,
  standing entries first,
  at most 12 entries, each cut to the fallback's per-entry cap (120 characters
  by default, less when the fallback shrinks to fit its budget).
- **Evidence** — this turn's files, then the fill of earlier evidence, drawing
  from its allotment (evidence-context-assembly.md §2.2). Each current-turn file renders **once**,
  in full or as a stub, or past the head limit is counted in the omitted marker
  (evidence-context-assembly.md §2.1); the section's floor is that part of the
  block (bounded as §7 states).
- **KB results** — ranked; keep top matches that fit, per-item capped by
  `KB_MAX_SOLUTION_CHARS`.

---

## 6. Bounding the reserve

The reserve must itself be bounded, or "one jar" is a fiction: a user pasting a
30K-token log into chat would make `reserved > resolved_budget`, driving
`section_budget` negative and zeroing every variable section (and possibly
exceeding the hard limit).

- **`user_message`** is capped. Oversized pasted *data* should be routed through
  the existing intake file-ification (pasted content → `UploadedFile`) so it
  lands in evidence (compactable) rather than the un-trimmable reserve; what
  remains in `user_message` is truncated with a visible `[… truncated, N
  tokens …]` marker.
- **Current-turn evidence** is bounded by the evidence block's bounds, sized
  from what the reserved sections leave: a fresh upload that does not fit
  renders as a summary stub, and past the head limit is counted in the omitted
  marker, so a huge one cannot blow the budget while INV-1 still holds
  ([Evidence Context Assembly §2.1](./evidence-context-assembly.md)).
- **Continuity** is guaranteed but **bounded**. *As built*, this is realized via
  the conversation section's **floor** rather than a separately-reserved
  last-exchange render: the conversation section's lowest fidelity is the compact
  history (`_build_compact_history`), which *always* includes the latest turn
  (and the previous turn when available). Granting that floor in pass A (the
  conversation section is high priority) gives the same guarantee — "continuity
  is never zero" — without rendering the last turn twice (once reserved, once in
  history). The compact history is bounded by construction (state-summary +
  short turn digests).
  > **Behavior change worth noting:** the *guaranteed* continuity is now the
  > latest turn (carried by the compact-history floor), down from the prior
  > `HISTORY_VERBATIM_TURNS = 3` always-verbatim turns. Deeper history is
  > *best-effort* via the graduated history when budget allows. This is the
  > intended trade — latest turn guaranteed, the rest pressure-driven — not a
  > regression.
- **Engine-generated blocks** (`identity`, `core_context`, `milestones`,
  `inquiry_state`, `pending_action`) are bounded by construction — short,
  fixed-shape strings the engine emits. `system_feedback` can grow with
  the turn's notices, so it is **bounded** at its cap too, by whole notices:
  `system_feedback_block` renders them from the head of the record's list and
  replaces the rest with one line saying how many it omitted, cutting a notice
  only when no whole one fits (the first, head-cut with the record's marker,
  #2499). This is what substantiates INV-2 for the whole reserve, not
  just `user_message`. `<fix_verification>` (#1906 D7: the fix
  attempts, the resolution legs and readiness, the open symptom asks) is bounded by
  construction and capped at `FIX_VERIFICATION_MAX_TOKENS` with its tags kept;
  it is reserved rather than a floor-0 variable section because pressure is
  what the long post-fix cases that need it bring.
- **`hypotheses`** (#3395) is the turn's id surface: the schema lets the model
  write against its `cn_...` and `[hyp_...]` ids, and a turn that cannot see
  them restates causes as duplicate nodes. In DIAGNOSIS it is the whole
  `<causal_graph>` on every turn, and in MITIGATION and TREATMENT while cause
  work is live (`cause_work_live`, #3711); otherwise those two show the standing
  causes, each with its chain's node ids. It is capped at
  `CAUSAL_GRAPH_MAX_TOKENS` by whole lines, never by a head cut, and a
  per-root note is never dropped while the notes fit: over the cap each
  reason's note is stated once, after the chains, with the ids of every node
  carrying it (a held root's note is the same text on every root), at each
  width inline before grouped; statement text is cut, then dropped, and only
  then are chain lines cut from the tail, counted, the notes kept. A notes
  block too large for the cap alone is replaced by one line naming its
  reasons. Only on INVESTIGATING turns, the one template that shows
  it. Reserved, it is also in what the evidence block is sized from, and the
  starvation trigger counts it.
- **`evidence_needs`** (#3395) carries the `eneed_` and `ev_` ids the schema
  updates by id, the same class as `hypotheses`. It is bounded by construction
  (at most 15 entries in each of its three sections, about 2,900 tokens) and
  reserved within `EVIDENCE_NEEDS_MAX_TOKENS` (800). Over the cap it is
  re-rendered tighter, never cut: without the motivator lines, then with
  texts cut to 60 characters, then with 10, 6, 3 and 1 entries per section,
  the entries left out counted on the block's overflow lines, with the ids
  the full shape would show listed on an `ids not shown:` line. The surfaced
  causal asks hold at most half the slots while other needs wait. Every id
  stays on the prompt, and the STOPPED-asks header is never cut.
  The block never moves the fallback boundary: when it alone would leave
  less than `PROMPT_MIN_VIABLE_TOKENS` of room, the starvation backstop
  rebuilds the assembly with its cap lowered to what leaves that room (a
  lower rung, or the bare marker when none fits), and falls back only when
  the turn is starved without it too (§7).
- **`working_conclusion`** (#3405) is the leading hypothesis restated by the
  engine: its statement, likelihood, a sentence counting its evidence, its
  evidence ids and, when other validated causes contest it, the NOTE that
  holds identification. Below the conversation it was cut on 2.7% of the
  stored late turns at the shipped target after the template trim, so it is
  reserved within `WORKING_CONCLUSION_MAX_TOKENS` (200; the stored blocks
  measure at most 166). Over the cap it is re-rendered tighter, never cut:
  five evidence ids with the rest counted, then without the reasoning line,
  then with the statement cut, in the budget's own count, to the longest
  head (at most 300 characters) the cap leaves, and the ids only counted.
  The NOTE is kept at every shape. Only on INVESTIGATING turns, the one
  template that shows it. It is the first reserve to give way (§7): it
  restates what the graph already shows.
- **`user_message`** gives way next: still starved after the needs block has
  given way (to its marker when lowering it does not close the deficit), the
  backstop cuts the message in place to what closes the rest, when the cut
  still quotes the message's first 500 characters, which is all the fallback
  would quote (judged on the cut itself), and logs `prompt_message_gave_way`. The fallback
  would drop the case's evidence, conversation and KB and cut the message to
  500 characters anyway.
- **Template skeleton** is measured each turn, not cached: it is the first
  build's rendered total less the token count of its sections (§4 step 5).
  Caching by
  (state, stage, knowledge_query) is unsafe — the DIAGNOSIS skeleton also varies
  by zone (`_get_diagnosis_focus_emphasis`), and any template edit would silently
  invalidate the cache (a drift class this codebase has been bitten by).
- **`reserved > resolved_budget`:** degrade deterministically — apply the
  `user_message`/stub caps first; if the reserve still exceeds the budget,
  `section_budget` floors at 0 and the **starvation backstop (§7)** switches to
  the minimal template. The result is never a negative budget.
- **`margin`:** `section_budget = resolved_budget − reserved − margin`. The
  margin is a small buffer absorbing `estimate_tokens` error (tiktoken used as an
  Anthropic proxy is inexact). It only bites when `target ≈ hard limit` (small
  models); on the flat-32K-under-a-big-window case the estimation error is
  harmless.

---

## 7. Overflow & starvation backstop

The minimal `FALLBACK_*` template (which carries the load-bearing safety
constraints: no-confabulation, hypothesis-evidence ordering, closed-case
boundary) **must include a current-turn evidence stub slot** so INV-1 survives
the fallback. Today's `FALLBACK_INVESTIGATION_TEMPLATE` has no evidence slot at
all — so firing it on a fresh upload would drop the just-uploaded file, which is
the original turn-8 bug re-triggered in the *exact* tight-budget scenario INV-1
exists to prevent. The fix is part of this design: the `FALLBACK_*` templates
gain a minimal current-turn slot (the reserved addressable stub: `file_id` +
`file_backed` + a one-line head), and the fallback path injects the reserved stub
into it. The `FALLBACK_*` templates also carry a **compact journal slot**
(strictly capped, §5.2) — the journal is the anti-amnesia memory, and the
tight-budget case that triggers the fallback is precisely when re-treading
ruled-out hypotheses is most likely, so it must survive the fallback too.
They also carry the previous turn's `system_feedback` (#1688). On the main
prompt the notice is part of the reserve, and dropping it in the fallback would
lose the engine's correction on exactly the turn that degraded. It renders
guarded above the user's message, capped head-first at 100 tokens
(`_FALLBACK_FEEDBACK_MAX_TOKENS`, counted in tiktoken's `cl100k_base`, the
tokenizer the fallback's size bound is stated in), so it adds a bounded amount
to the worst case.

The fallback is reachable by **two** triggers, not just hard-limit overflow:

1. **Hard-limit overflow.** After assembly, if the measured total exceeds the
   model's hard limit (`window − response_reserve`): trim lowest-priority
   sections further; if still over, switch to `FALLBACK_*`.
2. **Starvation (the common painful case).** If `section_budget` — or more
   precisely the **minimum-viable set**, which is just the reserve itself
   (system template + identity/core/milestones + bounded `user_message` +
   `system_feedback` + the **reserved last exchange** + the **current-turn
   stub**) — leaves less than `PROMPT_MIN_VIABLE_TOKENS` for any variable
   content, switch to `FALLBACK_*` *proactively*, independent of the hard-limit
   check. Its smaller skeleton frees the room a normal template would have
   wasted, so a small-target deployment gets a usable prompt (reserve + stub +
   last exchange, per the fallback's slots) instead of a near-empty one that's
   technically "under limit."

   Before it falls back, reserve that has a smaller form gives way, in order:
   the working conclusion, then the `evidence_needs` block (each to a lower
   shape, or to its marker), then the user's message (§6). The turn falls back only when neither closes the
   deficit.

**Where the boundary is.** The fallback is for a target the template cannot
fit. The template is most of the jar: on a minimal case (`len // 4`, through
`get_prompt_for_case`, after #3711) the investigating templates
measure 25,051 (DIAGNOSIS), 20,252 (MITIGATION) and 22,936 (TREATMENT) tokens
with no tools, and 26,030, 20,761 and 23,446 with every tool name. MITIGATION and
TREATMENT end with the cause rules while cause work is live; once it is not they
measure 17,661 and 20,344 with no tools, 18,170 and 20,854 with every tool name. DIAGNOSIS on
a symptom-verified case, as every squeezed late turn of the stored corpus was,
measures 24,542 and 25,385:
Zone 1's procedure renders only until the symptom is verified. The smallest
target that emits the main template on a minimal case is 11,360 (INQUIRY),
21,957 (MITIGATION), 24,641 (TREATMENT) and 26,755 (DIAGNOSIS; 27,734 with
tools); with no cause work live, 19,365 (MITIGATION) and 22,049 (TREATMENT).
Below those, every turn runs on the fallback (about 560 tokens), so a target
chosen to fit a small model's window gives investigations no evidence,
conversation or KB context: serve the model with a larger window instead.

At the shipped default the largest rendering leaves about 4.2K tokens beside
it. The worst stored turn's reserve takes about 2.3K, and the standing facts,
reserved since #3413, up to about 0.85K more on stored cases (1.5K at the
journal cap): about 3.2K together, at most. A long
user message gives way before the case does (§6); a turn whose reserve still
passes that reaches the fallback at the default. Growth is held by
`test_template_size_pin.py`, which pins each rendering under a ceiling and ties
the largest to the room the case needs at the default: a template that grows
fails it, and raising a ceiling is the decision.

**What the starvation trigger does and does not reserve (#610).** It compares
`variable_room` (target − template − reserve − margin) against
`PROMPT_MIN_VIABLE_TOKENS` *without* subtracting the floors pass A will grant.
That is a documented non-goal, not an oversight:

- **What it guarantees.** Whenever the main template is used, the allocator's
  section budget is at least `min_viable`. Pass A grants evidence first. Its
  floor is this turn's files (#3252), but never more than leaves the
  conversation its compact render, up to `min_viable − max_chars_per_item/4`
  tokens of the section budget, nor less than `max_chars_per_item/4` (the
  section budget itself when that is smaller). So the
  conversation receives its compact render or at least
  `min_viable − max_chars_per_item/4` tokens of continuity — **500 at the
  shipped defaults** (1500 − 4000/4). Evidence and
  continuity therefore always carry content on a main-template prompt; the
  guard is `test_no_section_vanishes_unmarked_on_the_assembled_prompt`, which
  sweeps the band just above the fallback. A deployment that raises
  `EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM` to `4 × PROMPT_MIN_VIABLE_TOKENS` or
  more gives up that bound: continuity can then be reduced to the marker
  without the fallback firing. Raise `PROMPT_MIN_VIABLE_TOKENS` with it.
- **What it does not.** It reserves nothing for the sections below the
  conversation (journal, KB, entity highlights). Those degrade in strict
  priority order and, when squeezed to nothing, carry INV-4's marker. They
  are cut anywhere between the fallback threshold and the case's uncut size,
  which grows with the case: at the shipped target an ordinary mid-length
  case sits in that band for many turns (#3395). Engine state the turn's
  schema writes against is therefore reserved, not ranked (§6).
- **Why not subtract the floors.** Firing the fallback whenever the floors
  would not leave `min_viable` over would move that band to the fallback, which
  keeps no evidence tiers, no KB and no conversation beyond the last exchange —
  trading prompts that still carry evidence and truncated continuity for
  sections that are already marked, and inverting the allocator's declared
  priority (INV-1 evidence outranks continuity, continuity outranks the rest).

**The fallback is a fixed minimal template, not a re-allocation.** When it fires,
the engine switches to the `FALLBACK_*` template with only its fixed slots
(problem/milestone/hypothesis summaries, the compact journal, the current-turn
stubs, the previous turn's notice and the user's message — no evidence tiers,
conversation history, KB, or entity highlights) and does **not**
re-run the allocator against the smaller skeleton. The fallback is a *safety
mode*, not an optimization: simpler, predictable, and small-model deployments are
degraded by nature. (The "frees the room" phrasing means the smaller skeleton is
what lets the fixed slots fit — not that freed budget is re-poured into the full
section set.)

The fallback's size must fit the budget of the call that falls back to it,
because the overflow arms return it without measuring it against the model
ceiling. The arms pass the budget they hold: the hard ceiling when there is one,
the resolved target otherwise. The runtime recovery holds none, so it
uses `_FALLBACK_MAX_TOKENS`: `MIN_PROMPT_BUDGET`, the smallest ceiling
`resolve_model_budget` returns (a caller's `target_tokens` can set a lower one,
§3), less room for the degraded-mode notice it appends.

The fallback's channels are capped (mostly in characters), which keeps an
ordinary case well inside the smallest budget. A case at every cap need not fit,
and dense text such as log lines full of timestamps and ids, or CJK, takes
several times the tokens at the same length. So `get_fallback_prompt_for_case`
measures the render and shrinks one over budget: the quoted case context first,
the user's message only if the context at its minimum still does not fit. It
narrows the cap factor between that minimum and the render over budget, and
keeps the largest render that fits. The stubs, ids, fence structure and the
notice's own cap stay, and a cut user message is marked as cut. The measure is
cl100k when tiktoken can load it and the UTF-8 byte count when it cannot, so it
never understates. It covers the prompt the engine assembles: the response
schema and its rules, which some providers need in the prompt, are added when the
call is sent, outside every prompt budget, the main prompt's too.

**The files' room.** On a step that can search no file, room that is free goes to the
case's files. It is one of two:

- **the caller's** (#3726), on the answer after a gathering step. A model that is shown
  the schema in the request's format is not sent it as text (`schema_reaches_model`),
  and the room is the tokens of that text. The recorded target rises by it, never past
  the model's window;
- **what the target leaves empty** after the margin (#3737), on a step given no tool
  that searches a file (§2.1, rule 4) and no caller's room, when the case has files or
  evidence rows and is not terminal. The target does not rise.

They are never added together. In one pass a larger file could take the place of
several small ones that the caller's room alone would show. So that answer can leave
room empty (§15, item 4).

The prompt is that of the steps above, byte for byte but for the clock, which each build
reads anew, and the evidence block: every section is sized with the block as fitted
without the room, and the block is then replaced by that fit with the room added to it.
So no file, row or quote is shown less fully for it. The larger build also tries the
fence value of the one it grows, and has another only when its content holds that one or
needs the corrective retry (`prompts/fence.py`, "Scope"). What the block does not use of
the room stays unused. The fallback prompt gets no such room.

The room leaves the margin free under the model's window. The larger prompt is counted
again, because a new fence value can cost more on every tag. It is sent only within the
target when it took what the target left, and only within the window, when known, when it
took the caller's room. Otherwise the prompt built before it is sent and recorded.

The room also shows whole a file that the per-item cap had cut, up to four item caps,
so a single cut file is enough for a step to use it.

**What a schema sent as text costs.** A provider that is sent the schema as text receives
the schema and its rules beyond the target. A step that can search no file now fills the
target where it left room before. So a server whose input limit lies below the target
plus the schema and its rules rejects more turns than before, and each is tried once more
with the fallback prompt (§7.1).

The remedy is an entry for the model in `MODEL_CONTEXT_WINDOWS` whose `response_reserve`
covers the reply and all that the send adds after the prompt is budgeted (the schema and
its rules). It never takes the target below 2,000 tokens. A target below the stage's
template gets the fallback prompt.

A fallback provider that needs the text after a prompt with the caller's room is sent
both, so up to that many tokens more.

When the window is unknown (local/uncurated) and the caller sets no cap (§3),
there is no hard limit to check;
the section budgeter still bounds to the resolved budget, and the starvation
trigger still applies.

Every backstop event logs at WARNING (`prompt_overflow_trimmed` /
`prompt_overflow_fallback` / `prompt_starvation_fallback`) with token counts and
the action taken — rare, visible, never silent.

The pre-send overflow/starvation backstop above runs on every turn (the allocator
is the only assembly path). The **runtime recovery (§7.1)** is the complementary
net for the case where our *estimate* of the model window is wrong.

### 7.1 Runtime recovery: provider context-length rejection

The pre-send checks above assume our *estimate* of the model's window is right.
It may not be: a corporate proxy or an aggregator (e.g. OpenRouter) can enforce a
**smaller** limit than the registry says, a model may be served with a reduced
context, or the tokenizer may underestimate. In those cases the provider returns
a context-length error (typically HTTP 400 "maximum context length" /
"reduce the length") even though our pre-send measurement passed — and, left
unhandled, the case is **permanently blocked** (every turn re-fails identically).

So the backstop is also an **exception handler**, not only a pre-send gate:

1. Classify the provider error as context-length-exceeded (provider-agnostic:
   match the common signals — HTTP 400 + "context length" / "maximum context" /
   "too many tokens" / "reduce the length"). This is a *distinct* recovery from
   the generic retry path — a context-length 400 is otherwise non-retryable.
2. Recompile the turn with the minimal `FALLBACK_*` template and **retry once**.
3. If it still fails, surface a clear, actionable error (the operator's
   `PROMPT_TARGET_TOKENS` exceeds what their gateway/model actually accepts).

This turns a permanent block from a configuration/estimate mismatch into a
one-time graceful degradation, and is the runtime complement to the registry
being best-effort (the operator owns the number; the runtime catches when the
number is wrong). Logged at WARNING (`prompt_context_error_recovered`).

---

## 8. Token accounting

`token_estimation.estimate_tokens(text, provider, model)` provides real token
counts:

- tiktoken `cl100k_base` for OpenAI/Fireworks **and** as an offline proxy for
  Anthropic (the network counter is avoided — no per-item round-trip),
- character fallback only when no tokenizer is available.

Two tiers, by design (principle 3):

- **Selection** (which compaction level for a section) may use a cheap char→token
  estimate to avoid rendering every level — bounded latency.
- **Authoritative** accounting — the reserve total, `section_budget`, and the
  final assembled-prompt measure that the backstop checks — is token-native.

---

## 9. Settings / knobs

| Setting | Default | Role |
|---|---|---|
| `PROMPT_TARGET_TOKENS` | 32000 | the jar — whole-prompt budget |
| `MODEL_CONTEXT_WINDOWS` | — | operator override of the model registry (window **and** `response_reserve`) |
| `response_reserve` (per model) | 8K–16K by model | registry field; held out of the window before allocation (§3) |
| `EVIDENCE_CONTEXT_BUDGET_FRACTION` | 0.6 | evidence **cap** (ceiling), as a fraction of `section_budget` |
| `EVIDENCE_CONTEXT_MAX_CHARS_PER_ITEM` | 4000 | per-item upper cap |
| per-KB-item upper cap | 800 | a constant, `KB_MAX_SOLUTION_CHARS`; no setting changes it |
| `PROMPT_CONVERSATION_HISTORY_MAX_TOKENS` | 8000 | conversation **cap** for pass B, over a render of at most three recent turns and seven as one line each (constants, no setting) |
| `PROMPT_JOURNAL_MAX_TOKENS` | ~1500 | strict cap on the standing facts and the narrative journal together (§5.1/§5.2) |
| per-section floors | new, **default 0** | optional minimums for pass A; see §15.1 (continuity is already reserved, so likely unused initially) |
| `PROMPT_USER_MESSAGE_MAX_TOKENS` | new | cap on the reserved `user_message` (§6) |
| `PROMPT_MIN_VIABLE_TOKENS` | new | starvation-backstop threshold (§7) |

The existing per-section constants are reinterpreted as **caps**, not
independent budgets. Floors are new and small.

---

## 10. Edge cases

- **Small/local target (e.g. 8K).** The template alone (17.2K–26.0K, §7)
  passes the target, so every investigating turn takes the **starvation
  backstop (§7)**: the small `FALLBACK_*`
  template replaces the large one, and because it now carries a current-turn stub
  slot, the prompt still contains the reserve + last exchange + the
  addressable stub of at least one of this turn's files + a little content.
  Coherent, no overflow, not near-empty.
- **Large target (e.g. 64K on an advanced model).** Greedy pass B fills more
  evidence, and cuts the journal, the KB results and the conversation less. A
  conversation the smaller target had cut to its compact form can come back in a
  fuller one (§5.2), when that fits its own cap
  (`PROMPT_CONVERSATION_HISTORY_MAX_TOKENS`). No target lifts the turn limits
  (§13).
- **Huge pasted chat message.** `user_message` cap + intake file-ification keep
  the reserve bounded (§6); the pasted data becomes compactable evidence.
- **Unknown model.** Window unknown (a model the registry does not list and no
  override names) → trust the target; no hard-limit check unless the caller sets a
  cap (§3); section budgeter +
  starvation trigger still apply. A known chat model reached through the router
  is not unknown (§3).

---

## 11. Observability

Built in #3411. A section is **squeezed** when its allotment is more than
`SQUEEZE_THRESHOLD_TOKENS` (8) under its natural (uncut) size, with cause `cap`
when its own cap bound it and `budget` when the target did
(`context_builder/allocation.py`). Sizes are the ones the allocator, the
evidence renderer and the backstop already hold; nothing is rendered to measure.

- **Per-turn record.** One INFO `prompt_allocation` line per turn, and the same
  record on the turn history (`TurnProgress.prompt_allocation`, never rendered
  into a prompt): the resolved target (with the caller's files' room, §7) and hard ceiling,
  the assembled total,
  the uncut total (assembled plus what budget cuts withheld, each up to its own
  cap), `{natural, allotted, cause}` for each section cut, the fallback reason,
  and the journal's entries and those not shown whole by `entry_type`. It is
  the last build's (on a fallback turn, the prompt assembled before the fallback
  replaced it); the turn's `squeezed` is the worst cut over all its builds. The
  conversation renders a fidelity, not a size: it is judged on the fidelity it
  rendered against the one its own cap admits.
- **Counters.** `faultmaven_investigating_model_turns_total{provider, reason}`
  (`none | starvation | overflow | context_length`),
  `faultmaven_prompt_allocation_turns_total{turn_band, squeezed}`,
  `faultmaven_prompt_section_squeezed_total{section, cause}`,
  `faultmaven_prompt_uncut_tokens{turn_band}` and
  `faultmaven_prompt_overflow_actions_total{action}`. Reading them:
  `docs/operations/monitoring/lifecycle-metrics.md` §"Prompt budget".
- Backstop events are also logged at WARNING (overflow and starvation).
- `/admin/config/status` reports `prompt_budget`, the budget a turn's first
  build is sized to, through the function the engine sizes with
  (`prompt_sizing_identity`); `/debug/llm-providers` resolves it through the
  same function.
- Not counted: a question on a resolved or closed case, answered through its
  own build (`terminal_turns.py`). Evidence's natural size leaves out its fixed
  item caps (the per-item character cap, save where the files' room lifts it, §7, and the
  five most recent engine inferences), which are not budget.

---

## 12. Invariants the allocator must satisfy

INV-1 to INV-5 are properties of the allocator's structure, asserted by tests
(§14). INV-6 is design, not built:

- **INV-1 (current-turn floor / INV-EC-1):** ≥1 current-turn upload is always
  present, at minimum as its `search_file`-addressable stub, regardless of how
  tight the budget is, and every other one is present or named by id in the
  omitted marker. *As built*: in the normal path via evidence being
  priority #1 with a floor that covers the current-turn files' renders up to
  the continuity room (§7), the renderer fitting to that same bound;
  in the tightest-budget path via the **`FALLBACK_*` current-turn stub slot**, so
  at least one of this turn's files keeps its stub there (verified by
  `test_prompt_budget_allocator.py`). Not fully met today: §2.1, rule 2.
- **INV-2 (reserve present & bounded):** every reserved item — system template,
  security constraints, `identity`/`core_context`/`milestones`/`inquiry_state`/
  `pending_action` (small by construction), `user_message`, `system_feedback`,
  `exclusions`, `fix_verification` (capped), `hypotheses` (capped), `evidence_needs` (capped),
  `standing_facts` (the journal cap),
  the last exchange, and the current-turn stub — is bounded (§6), so the reserve
  cannot grow without bound.
- **INV-3 (fits the budget):** the assembled prompt's measured tokens are **≤ the
  model hard limit** (strict — the safety-critical bound), and **≤ resolved
  budget within the §6 `margin` tolerance** (not exact equality, since the
  Anthropic-proxy estimate is inexact), plus the caller's files' room where there is
  one (§7). A prompt grown by the files' room is sent only when its own count is within
  the target, or within the hard limit when the room is the caller's.
- **INV-4 (no silent loss):** any compaction/elision/drop leaves a marker; a
  non-empty section is never quietly removed. *As built*, the rule is keyed on
  the **outcome**, not on an allotment threshold: any variable section that had
  content and would render as `""` renders as the bare `[...]` marker instead
  (the journal's inside its element, #3322), whatever emptied it (#610). Three things can: an allotment of 0; an allotment
  of 1–2 tokens, where `_truncate_to` cannot fit even its marker; and a head cut
  of a **fenced** section that lands inside its opening delimiter, which
  `reseal` must refuse — for `entity_highlights`, whose renderer preamble
  precedes its fenced element, that is every allotment up to roughly the
  preamble plus the opening tag (69 of the 246 allotments of the block the
  tests sweep), not two. The marker is **charged to the margin**, not taken from another
  section — a section ends up empty only when its allotment could not hold its
  content — at 1–2 tokens each (the journal's element about a dozen; under 30
  across all seven) against
  `PROMPT_OVERHEAD_MARGIN_TOKENS` (256). An *empty* section (no content existed)
  still renders as nothing. What INV-4 does **not** promise is room: sections
  below the conversation carry no floor, and at a small target they may be
  reduced to the marker without the starvation fallback firing (§7).
- **INV-5 (never negative):** `section_budget` floors at 0; an oversized reserve
  degrades via §6 caps and the §7 starvation backstop, never a negative budget.
- **INV-6 (composition), design, not built:** every prompt satisfies rules 1 to 3
  of §2.1. No test asserts it.

---

## 13. Implementation status

| Component | Status |
|---|---|
| Budget number + model context-window registry | Implemented |
| Resolved budget as allocator input (§3) | Implemented |
| Top-down priority-greedy allocator with floors + caps (§4–§5) | Implemented — `context_builder.assembly._allocate_sections` |
| Pressure-driven compaction (§5.2) | Implemented for fit. The conversation also has limits by turn count that apply whatever room is left, against §2 principle 4 (#3643): only the state summary after turn 15 (`STATE_SUMMARY_TURN_THRESHOLD`), and before that at most three recent turns and seven more as one line each |
| Reserve bounding incl. current-turn floor (§6, INV-1/INV-2) | Implemented (continuity via compact-history floor; INV-1 via evidence floor + fallback slot, not fully met: §2.1, rule 2) |
| Overflow **and starvation** backstop (§7) | Implemented — `templates.assembly._assemble_allocated` |
| `FALLBACK_*` templates: current-turn stub slot + compact journal slot (§7) | Implemented |
| Runtime context-length-error recovery → one `FALLBACK_*` retry (§7.1) | Implemented — `milestone_engine.generation.StructuredOutputGenerator.generate_structured_output` wrapper |
| Token-native accounting (§8) | Implemented (`TokenBudget`, token-native only) |
| Sole assembly path | The allocator is the only path — the char-based first draft and the `PROMPT_ALLOCATOR_*` gate flags were removed |
| Unused room to the case's files on a step that can search none (§2.1 rule 4, §7) | Implemented (#3737) — `templates.assembly._assemble_allocated` |
| Composition rules 1 to 3 on every prompt (§2.1, INV-6) | Design, not built; no test. §2.1 says which part of each rule is built |
| Invariant test matrix (§14) | Implemented — `tests/.../test_prompt_budget_allocator.py` |

The allocator assembles every prompt; there is no alternate path to fall back to.

Evidence-creation timing (when `Evidence` rows are born) is a separate concern
and is not covered here.

---

## 14. Acceptance criteria & rollout

This changes the prompt assembly on **every turn**, so it ships behind
validation, not as a flip:

**Acceptance — invariant test matrix.** Across
`{small, large target} × {short, long history} × {few, many evidence} ×
{KB on/off} ×` every dispatch path (INQUIRY, INVESTIGATING DIAGNOSIS
zones/MITIGATION/TREATMENT, knowledge-query, TERMINAL):

- assembled tokens **≤ hard limit (strict)** and **≤ resolved budget within the
  `margin` tolerance** (INV-3 — assert with tolerance, not exact equality, or the
  test flakes on estimation drift),
- the reserve is always present (INV-2) and a current-turn upload survives
  (INV-1),
- **the starvation fallback still satisfies INV-1** — a dedicated case that fires
  the `FALLBACK_*` path on a fresh upload and asserts the file's stub is present
  in the fallback prompt (so this hole cannot silently reopen),
- **the fallback retains the journal** — assert the compact journal survives the
  `FALLBACK_*` path (anti-amnesia in the tight-budget case),
- **runtime context-length recovery** — simulate a provider context-length 400
  and assert exactly one `FALLBACK_*` retry, then a clear error if it still fails,
- the starvation/overflow backstop is reachable and the fallback retains its
  safety constraints,
- no section is dropped without a marker (INV-4),
- `section_budget` is never negative (INV-5).

The allocator is the sole assembly path, guarded by the invariant matrix above
rather than a rollout flag. Changes to it are validated by that matrix plus the
sim/playbook eval before merge.

---

## 15. Open decisions for review

1. **Do any variable sections still need floors?** Continuity is now guaranteed
   by the reserved last exchange (§4) and the current-turn stub, so the variable
   sections may need *no* floors at all — caps + strict-priority greedy fill may
   suffice. *Recommended: start with no variable-section floors; add one only if
   a section proves it's routinely starved.* *Answered for the causal graph
   (#3395): it was routinely starved, and a floor would not do (pass A's
   floors are invisible to the evidence renderer's bounds), so it is reserved
   within its own cap (§6).*
2. **Priority of older conversation vs *historical* evidence** (§5.1 items 1–2):
   keeping evidence as one high-priority block is simplest. Splitting historical
   evidence below older conversation is more faithful but more complex.
   *Recommended: keep as one block initially.*
3. **`PROMPT_MIN_VIABLE_TOKENS` value** (§7 starvation threshold) — what minimum
   variable-content headroom is "worth a full template" before the fallback is
   the better use of the budget. Open beside it: a compact DIAGNOSIS tier
   between the full template and the fallback (`INVESTIGATION_BASE` without the
   stage block is about 12K) would serve small targets, but it is a reduced
   rule set against the same schema and needs live evaluation; worth doing only
   if small local models become a supported target.
4. **What the composition rules (§2.1) leave open.** No answer is proposed here:
   - the order that decides what stays whole beyond this turn's files;
   - whether the limits by turn count (§13) stay;
   - how evidence, conversation, runbooks and journal share the room. Rule 4 gives the
     files only what the sections below them leave;
   - how small the fixed instructions must get (their sizes:
     [Prompt-Sizing Optimization §7](./prompt-sizing-optimization.md));
   - the evidence cap's cliff on a step that has search tools. A prompt just past the
     target is built again with the template taken out of the budget, and the cap, now a
     share of less, drops more than half of the files. At DIAGNOSIS with `search_file`, in
     authored cases with files of 3,900 characters and the production model's tokens
     (`azure`), 5 files are shown of 5, but 2 of 6, of 8 and of 12. The model can search
     the others. Another base for the cap would change the size of those prompts, which
     needs real data and a live test;
   - what the answer after a gathering step leaves empty beside the caller's room (§7). That
     room is the same at every investigating stage, which all send one schema (#3711): about
     16,500 of the production model's tokens (`azure`). In authored cases with 20 files of
     3,900 characters it shows 13 files at DIAGNOSIS, 15 at MITIGATION and 14 at TREATMENT;
     once no cause work is live (`cause_work_live`), 16 at MITIGATION and 15 at TREATMENT.
     Under the target plus that room, less the margin, it leaves about 5,000, 6,500 and
     5,500 tokens, and then 7,500 and 6,500.
     Giving it that room without showing another file less fully needs a second pass. On
     209 stored cases, giving it in one pass helps about 20 to 36 cases at each stage, but
     shows a file less fully than before #3711 in 7 at TREATMENT with cause work live and in
     6 at DIAGNOSIS;
   - where a healthy reading is kept once its paste is cut. A stub names a file
     but does not keep what it showed. The reading may be kept as an evidence row
     or as a journal `finding`; nothing guarantees either, and the narrative
     journal can itself be cut.
