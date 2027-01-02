# Evidence Context Assembly

> **Authoritative source:** `faultmaven/core/investigation/prompts/context_builder/`
> (`_build_evidence_context`, `_score_evidence_for_tier_a` in `evidence.py`;
> `_evidence_bounds` in `assembly.py`).
>
> This document specifies how the `<evidence_collected>` block presented to the
> LLM each turn is assembled from a case's `Evidence` rows and `UploadedFile`
> rows under a bounded token budget.
>
> **Related docs:**
>
> - Evidence model (two-table separation): [`evidence-driven-investigation-framework.md` §5](./evidence-driven-investigation-framework.md#5-evidence-model)
> - Prompt structure and where this block is injected: [`prompt-assembly-architecture.md` §2.1](./prompt-assembly-architecture.md)
> - Lifecycle (when evidence is born): [`investigation-lifecycle-logic.md` §1.2.1](./investigation-lifecycle-logic.md)

---

## 1. What this block must do

The `<evidence_collected>` block is the LLM's window onto the case's data. Per
turn it renders two kinds of item:

- **Evidence rows** (`case.evidence`) — claim-anchored extracts, each with a
  `source_file_id` back to an `UploadedFile` (the one fileless row is
  the engine's own `source_type=ENGINE_INFERENCE` M6 disconfirmation).
- **Uploaded files** (`case.uploaded_files`) — raw data with a preprocessing
  `structural_index`. A file becomes "orphan" when no `Evidence` row references
  it yet — which is always true of a file on the turn it is uploaded, because
  evidence is born reactively (the LLM emits `evidence_to_add` only after it
  reads the file's content).

Two hard requirements follow:

1. **The current-turn upload must always be visible.** The single highest-value
   item for a turn's task is the file the user just uploaded. The prompt's
   `_FILE_SELECTION_DEFAULT` rule even tells the LLM "default search target: the
   file uploaded this turn." The context builder must honor that — the
   current-turn file is never evicted by older evidence.
2. **No item silently vanishes.** Under budget pressure, items degrade from full
   structural index to summary-only; they are not dropped without a trace.

## 2. Model: current-turn priority floor + graceful fill

Assembly renders the **current-turn floor first**, then fills what it leaves
with earlier evidence, which degrades gracefully (a file's text → its row's summary or
its name → a count) instead of dropping at a cliff.

### 2.1 Current-turn floor (highest priority, bounded by the allotment)

Current-turn items are the `UploadedFile` rows this turn carried
(`UploadedFile.arrived_on(current_turn)`): the rows minted this turn, and an
earlier row the per-case dedup handed back for a byte-identical re-submission
(#3431). A re-submitted row carries `identical_to_prior_upload_at_turn="N"`,
N being its minted turn; the rows minted this turn come first and have the
first claim on full renders. A re-submitted row that `Evidence` rows already
cite is rendered here all the same, because those rows can show its summary
alone or be elided in directed analysis. They draw on the **whole** allotment of the evidence block,
ahead of every historical item; no share of it is held back for history
(#3252):

- **Current-turn orphan files** render first, in a dedicated floor pass, in
  upload order. Each one is **always present**: rendered in full (structural
  index, per-item capped) while it fits the allotment, otherwise as a **summary
  stub** (the `<uploaded_file>` tag with `file_id`, `file_backed` when its file
  is stored, and a "use search_file" note when the turn gives `search_file` and
  the file is stored; no body, #2375). Which ones render in full is chosen
  **smallest first** in measured tokens, with every stub costed first, so one large file cannot
  crowd out several small ones. At least one is in full: the smallest, when
  none fits the cap, while it fits the head limit below. They are marked
  handled so the fill of earlier evidence neither re-renders nor drops them.

The block is fitted in **tokens**, each piece measured with the prompt
budget's own counter (one token more a piece, for a merge across a seam), to
two bounds one function states and the section allocator grants
(`_evidence_bounds`): the **cap**, the evidence fraction of what the reserved
sections leave and no more than leaves the conversation its compact floor;
and the **head limit** for this turn's files, what leaves the conversation
the continuity the starvation trigger counts on ([Prompt Token Budget
Allocation §5.1, §7](./prompt-token-budget-allocation.md)). Neither exceeds
the section budget, all the allocator can grant. The compact
history is rendered before the block, so both are known. The close tag and
the omitted marker as it stands are reserved up front (counting the items
that may yet be left out); the room the marker's file ids add is set aside
only when a file is left out, and once, and the ids it names are settled
within that room, since ids differ in token count (#3264). Each entry is
rendered, measured, and rolled back if it does not fit. A forced-full file is allowed
only within the head limit; a stub past it is left out, and the files left
out are named in the omitted marker as this turn's (`current_turn_count`,
and `current_turn_file_ids` for as many of the first 20 as the room set
aside holds: fewer when the ids left out cost more tokens than the ones that
room was measured on, even where the block has room to spare, and never
more ids than that measurement named). Without the files' room (§3), which is added after
the allocator has run, the block never exceeds what the allocator grants, so the allocator
does not cut it, while the head limit holds the block's envelope and a marker
of counts alone (about 80 tokens); its cut of an evidence block remains as a
net, logged as a warning.

The guarantee is therefore: a current-turn item is **always present** (full
while it fits, summary beyond) or, past the head limit, **named as this
turn's** in the omitted marker; it is never evicted by historical evidence.
Not fully met today:
[Prompt Token Budget Allocation §2.1](./prompt-token-budget-allocation.md), rule 2.
This honors the prompt's `_FILE_SELECTION_DEFAULT` rule
without letting current-turn input overflow the evidence budget. History gets
what this turn leaves, so on a turn whose uploads fill the allotment, history
degrades to summaries; on a tool-less turn those are not recoverable by a
search, and current-turn priority is the rule regardless.

Before #3252 the floor was a reserve of half the allotment
(`current_turn_reserve_fraction`), and it worked as a cap: a small paste
uploaded beside a large log was stubbed once the log had spent the reserve,
while older turns' evidence filled the room it left. The setting is removed.

Before a case has any `Evidence` row (INQUIRY), the same floor and the same fill
(§2.2) render the uploaded files alone.

Why the floor keys on the **file** and not on the `Evidence` row: the turn
number advances before the prompt is built, and a file-backed `Evidence` row is
minted *after* the model answers (`_apply_investigation_updates`). So at every
prompt-build `ev.collected_at_turn < case.current_turn`, and the file the user
just uploaded has no row yet — it is always an orphan here, which is exactly the
arm above (a re-submitted file may already be cited; the floor names it all the
same). A second, row-shaped copy of this floor used to sit in the Tier-A
selection (force `collected_at_turn == current_turn` rows into Tier A, render
them first, exempt them from the budget downgrade) and could never fire; it was
deleted as obsolete in #1603, verified by a byte-for-byte render comparison
across all four shapes. `_evidence_arrived_this_turn` states the same invariant
for the `fresh_this_turn` attribute (#512).

Scope note: the floor covers current-turn **file** items. Current-turn
**engine-inferred** evidence (`source_file_id IS NULL`, the engine's own M6
failed-treatment disconfirmation row) is rendered with the other inferences (§2.2), not
in the floor.

### 2.2 What follows this turn's files

What this turn's files leave goes to earlier evidence. Which fill takes it depends
on whether the step can read a file for itself:

**A step that reads files by search** (directed analysis with `search_file`,
`_fill_to_search`). The top `recent_count` rows with their file's `search_map`; the
other rows as summary lines; the engine's own inferences; then the files no row
cites, newest first. A stored file's extract is elided, because the model reads it
with the tool. Before the case has a row, earlier files are rendered in full or as
stubs, as this turn's are, but none is forced to full; when they do not all fit, the
newest are kept, in upload order.

**Every other step** (`_fill_to_read`, #3683), before and after the first row. Each
claim takes its room from what the ones before it leave:

1. every row as a **summary line** with the turn its file was sent on and, when that
   file's text is not shown in the block, `text="not shown"`. No row has these
   attributes when they would cost a summary, or an inference of the next step, that
   fits without them;
2. the five newest **engine inferences** (`source_file_id IS NULL`), newest first;
3. the verbatim **quotes** of the top `recent_count` rows;
4. a **name line** for each earlier file no shown row names, newest first, up to a
   fifth of the allotment: its id, label and turn, that it was received and is not
   shown, and the command that produced a paste;
5. the files' **own text**: the previous turn's files first, then the rest, smallest
   first. It is the `<uploaded_file>` block, and it takes the place of the name line.
   When a row cites the file, a page capture's sections are in the order the question
   gives them and a low-confidence row's advisory stands above the text, and so they
   do when the file was sent again and is among this turn's files;
6. the other rows' **quotes**. They come last because in a long case they would
   otherwise take the room of every earlier file's text.

An earlier file that nothing in the block names is counted in **one grouped line**,
on either kind of step (or in the omission marker, where that line does not fit, §2.3):
`<earlier_files count="N" first_turn="A" last_turn="B" note="received, not shown"/>`.
Its room is set aside only when a file is left out, and it is set aside before the
rows: the block is fitted without it, and fitted again with it when one is, as for the
omission marker (#3264). The room comes only from what follows this turn's files, which
are the same in both fits.

**The command** is the first line that starts with `$ `, of the first two lines of
raw text. It is shown whole or not at all (over 160 characters, or going on past a
`\`), and on a line of its own: a cut, or words beside it, could hide from the secret
finder what it would find in the file (#3595).

**The ranking.** `_score_evidence_for_tier_a` ranks the rows: hypothesis linkage +3,
diagnostic data type +2/+1, structural richness +1, time-window coverage +4,
pre-mitigation up-weight +5, recency 0–1. The +5 pre-mitigation term fires only after
a mitigation verifies or is declared stable (`progress.mitigation.completed_at_turn`
set and the current turn past it) and applies to evidence collected at or before that
boundary: post-mitigation telemetry typically shows a stabilized system that no longer
exhibits the root cause's signature, so the RCA-relevant window is deliberately
weighted to match/exceed the time-window bonus (INV-24 context; see
[Lifecycle Logic §2](./investigation-lifecycle-logic.md)). The ranking decides which
rows are in the top `recent_count`, which summaries and quotes give way, and the
render order, most relevant first. It does not order the files' own text. Ties break on
recency (`collected_at_turn`, then `collected_at`) as part of the sort key, never on
the order of `case.evidence`: the repositories load it newest first, while rows minted
during a turn are appended to the end (#1609).

### 2.3 No cliff — graceful degradation

An item that does not fit is skipped and the fill goes on, so a large item never drops
what ranks below it. Only three kinds stop at the first that does not fit:

- **this turn's files**, whose stubs are placed in upload order, those sent for the first
  time before those sent again, and stop at the first past the head limit (§2.1);
- the **name lines**, newest first, so that the newest files are named;
- the **files of a search step before the first row**, newest first, for the same reason.

What is left out is always accounted for:

- an **earlier file** with a usable index or a row is named, or is counted in the grouped
  line or, as the last point says, in the marker. Naming every file has the first claim:
  on a step that leaves a file out, that line can displace a row summary or a quote that
  fitted without it, and the omission marker counts that row. The limit accepted for
  #3683, over the stored cases' steps with `search_file`: at most one row summary fewer
  than without the line, and none on a step that leaves no file unmentioned;
- a **row** or one of **this turn's files** is counted in the omission marker
  (`<evidence_omitted>`), and the engine's inferences in a count of their own, because
  nobody sent them;
- when the grouped line would take the block past its allotment, and past its size
  without the line, the marker counts the earlier files instead. That is a section too
  small for both (about 115 tokens), or one that this turn's files already fill.

The order has a cost: on a step without `search_file`, larger earlier files lose their
text to smaller ones, whatever their relevance. Their row's summary or their name line
stays. What is still not met:
[Prompt Token Budget Allocation §2.1](./prompt-token-budget-allocation.md), rule 2.

## 3. Token budget (model-aware)

The budget is a share of the prompt's own target, not a fixed character count.

- The assembly builds the sections for a budget
  ([Prompt Assembly Architecture §6](./prompt-assembly-architecture.md)): first
  the whole prompt target, then, only when that prompt passes the target, the
  target less the template and the margin. `_evidence_bounds` caps the evidence
  block at a fraction (`evidence_budget_fraction`, default `0.6`) of what the
  reserved sections leave of that budget, no more than leaves the conversation
  its compact floor, and no less than one item (`max_chars_per_item`), within
  the section budget (§2.1). On a step that can search no file, the files' room
  then adds what the target leaves empty
  ([Prompt Token Budget §7](./prompt-token-budget-allocation.md), #3737).
- Accounting is in **tokens** (via `faultmaven.utils.token_estimation`), with the
  char≈token/4 fallback when a tokenizer is unavailable. The per-item cap
  (`max_chars_per_item`) still bounds any one structural index, except where the
  prompt has the files' room: there,
  everything is shown at least as fully as without that room, which then buys, in
  turn: this turn's files in place of stubs; the texts of earlier files without one;
  whole, each earlier file that was cut, if it fits and is at most four item caps
  long, the previous turn's first, then the smallest; and the quotes still missing.
  What the cap keeps
  (`_cut_to_item_cap`, `context_builder/evidence.py`, #3595): an extractor's
  index and a page capture keep their start, because the extractor or the
  relevance rerank put what matters first. Raw text, such as pasted command
  output, keeps its start (at most two thirds of the cap) and its end (at most
  the last third), both cut at line ends, because its last lines carry the
  outcome; two lines after it say that the item stops there, the first of them
  plain text so that the finder does not read the item's lines as one YAML
  document with what follows. A cut can hide what marks a secret as one, and the
  prompt is redacted only once it is assembled, so the end is shown only when
  the secret finder reads the whole text and finds no credential in it, read
  both with and without network addresses (an address alone is none). That
  check only chooses the cut: it replaces no text. Assembly never runs it:
  `prepare_paste_ends` does, before the turn's first prompt build
  (`turn_generation.py`), on a redaction thread, for one turn at a time, its own
  and the newest first, within a fixed count of steps a turn, and assembly looks
  the answers up. A terminal turn's prompt renders no evidence and prepares
  nothing. Raw text keeps its start alone when it has no answer yet (the turn's
  steps ran out, or another turn's reading kept the slot for 0.25 s, so a later
  turn reads it, or the reading failed), when the finder finds a credential,
  fails, or would pass its limit or a text's own count of steps, when no line
  ends where a cut could fall, and when the store had already cut the text. What
  accompanies the cut is the unseen-text rule (`unseen_text_rule`, `templates/blocks.py`, #2401), rendered
  in `INQUIRY_TEMPLATE` and `INVESTIGATION_BASE`: the model describes only the
  part of an item it was shown and never states what the rest contains. With it goes
  the statement on `LISTED FILES`, which says what the block's list means and how to ask
  ([Prompt Token Budget Allocation
  §2.1](./prompt-token-budget-allocation.md), rule 3). The
  fallback prompt's upload stub carries only the cut marker.
- On a case long enough to need the second build, the share is far smaller than
  0.6 of 32,000: the template alone is most of the target in DIAGNOSIS
  ([Prompt Token Budget Allocation §7](./prompt-token-budget-allocation.md)).
- Under the allocator the block is fitted in tokens with the prompt budget's
  counter (§2.1). When no token budget is supplied (tests, internal callers),
  the cap is the fraction of a per-provider figure
  (`get_token_budget_for_provider`) at 4 chars a token, no less than twice
  `max_chars_per_item`, and `max_total_chars` (default 16000) only when no
  provider is named either. No engine turn is sized from that table.
  The current-turn floor may spend the whole cap (§2.1).

## 4. Tool addressability of fresh uploads

Visibility (§2) is necessary but not sufficient: the LLM must also be able to
*target* a fresh file. Both raw-data tools resolve a `file_id` as well as an
`ev_…` id:

- `search_file` already resolves an `evidence_id` against `case.evidence` and
  falls back to `case.uploaded_files` by `file_id`.
- `deep_analysis` resolves the same way (this redesign adds the `file_id`
  fallback; previously it accepted only `evidence_id`, so a fresh upload with no
  `Evidence` row was unreachable — the LLM would reuse the nearest existing
  `evidence_id` and analyze the wrong file).

Together, §2 + §4 close the upload→visibility→addressability loop without
requiring an `Evidence` row to exist first.

## 5. Rejected alternative — auto-promoting uploads to Evidence stubs

An earlier inline note in the code for files no row cites anticipated a "layer-3 fix:
engine-side auto-promotion of `UploadedFile` to `Evidence` stubs" so that every
upload always has an `Evidence` row (and thus an `evidence_id` handle).

This is **rejected**. The post-010 evidence model defines `Evidence` as
*claim-anchored*: a row asserts a specific symptom/causal/mitigation/solution
claim and feeds `CATEGORY_MILESTONE_MAP`, hypothesis linkage, and the Tier-A
value score. A stub has no claim; injecting claimless rows would pollute
milestone attribution and evidence scoring, and would contradict the
source-invariant's intent. The current-turn floor (§2) plus `file_id`
addressability (§4) deliver the same outcome — the fresh file is always seen and
always targetable — without manufacturing semantically-empty evidence. The LLM
still creates real `Evidence` for the file when it makes a claim about it, on the
same turn or a later one.

## 6. Invariants (for regression tests)

- **INV-EC-1 (current-turn presence):** when one or more files are uploaded on
  turn `T`, the rendered block at turn `T` accounts for **every** such file:
  rendered (full or as a summary stub), or, past the head limit, counted in the
  omitted marker's `current_turn_count` and named by `file_id` in its
  `current_turn_file_ids`, as many of the first 20 as the room set aside for
  them holds (§5). This holds even when
  the case already has `Evidence` rows that fill the historical budget, and for
  multiple uploads in one turn. Every rendered element is closed.
  Not fully met today:
  [Prompt Token Budget Allocation §2.1](./prompt-token-budget-allocation.md), rule 2.
- **INV-EC-1b (current-turn bound):** current-turn files render in full ahead
  of all historical evidence while they fit the block's cap; one that does not
  fit degrades to a summary stub. Which files render in full is chosen
  smallest-first; they are emitted in upload order. At least one current-turn
  file renders in full, the smallest when none fits the cap, while it fits the
  head limit; the block stays within the head limit, above the floor in §2.1,
  and the section allocator does not cut it. No share of the cap is held back for historical
  evidence.
- **INV-EC-2 (no cliff):** an oversized item is skipped and the fill continues;
  it does not `break` and drop every lower-ranked item behind it. §2.3 names the
  three kinds that do stop.
- **INV-EC-3 (graceful degrade):** a row whose file's text cannot be shown keeps its
  summary line, a current-turn orphan that cannot fit the allotment degrades to a
  summary stub, and every earlier file with a usable index or a row is named in the
  block or counted, exactly, in its grouped line or in the omission marker (§2.3) —
  rather than vanishing.
- **INV-EC-4 (model-aware):** the evidence token budget is a fraction of what
  the reserved sections leave of the budget the build is given (§3), which comes
  from the resolved prompt target: `min(PROMPT_TARGET_TOKENS, context_window −
  response_reserve)` when the window is known, lowered further by a caller's
  `target_tokens`.
- **INV-EC-5 (addressable):** `deep_analysis` and `search_file` both resolve a
  bare `file_id` for a file that has no `Evidence` row.
