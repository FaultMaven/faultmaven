# Tool-Result Context Budget

Metrics defined in `faultmaven/core/investigation/tool_loop_metrics.py`, emitted
from the investigation tool loop (`StructuredOutputGenerator._tool_augmented_generate`, `milestone_engine/generation.py`).
They answer one question: **what does the engine relay to the model, and what
does it cut off on the way?**

Gated on `ENABLE_METRICS=true` plus `prometheus_client` (graceful no-op
otherwise — see `faultmaven/infrastructure/shims/metrics.py`). A standalone run
does **not** set `ENABLE_METRICS`, so on that run the `tool_result_truncated`
log line below is the instrument, not the counters.

## What is being measured

Every tool result is truncated to `MilestoneEngine.TOOL_RESULT_MAX_CHARS`
(8000) before it re-enters the model's context. The result is cut head-first
and marked `[truncated]`, so the model can see that something is missing but
has no way to recover it.

Until [#1088](https://github.com/FaultMaven/faultmaven/issues/1088) that cut was
**completely silent** — no log line, no counter, nothing recorded that it had
fired. The clip rate was therefore not merely unmeasured but unmeasurable: the
only available estimate came from arithmetic across two unrelated log lines plus
a hand-measured wrapper size, for one tool, on one run.

The cap is a **single global constant shared by tools that are not alike**,
which is why every metric here is labeled by tool:

- `kb_qa` returns whole runbook sections up to `KB_SECTIONS_MAX_CHARS` (7,000)
  and lists the rest by title, so a clip here means redaction lengthened the
  result past the cap. The head-first cut then takes the end of the last
  section, and a section whose label it removed cannot be cited.
- `search_file` already shapes itself defensively around the cap: its
  `DEFAULT_CONTEXT_LINES` is kept small explicitly because "large context
  windows cause the `TOOL_RESULT_MAX_CHARS` truncation to cut off matches", and
  its compact result format is justified as fitting "far more results within the
  milestone engine's `TOOL_RESULT_MAX_CHARS` budget". Its clip rate therefore
  reports the health of a workaround, not an unmet need.

## Metrics

- `faultmaven_tool_result_relayed_total{tool}` — every tool result handed back
  to the model, counted at the same point the cap is applied: after PII
  redaction and after per-tool formatting, so it counts the string that actually
  enters the context rather than what the tool returned. Error results and the
  `deep_analysis` per-turn-limit notice are relayed strings too and are counted;
  they are short and never clip, so they dilute the clip rate only in the
  direction of **understating** it. This is the denominator.
- `faultmaven_tool_result_truncated_total{tool}` — the subset of the above that
  exceeded the cap and was cut. The numerator.
- `faultmaven_tool_result_chars{tool}` — histogram of relayed-result size,
  observed **pre-cut**. Buckets are dense either side of 8000 because the
  decision this instruments is where to put that boundary: "just under" and
  "just over" have to be distinguishable, and the tail beyond it says whether
  the overflow is a trim or a different order of magnitude.

The `tool` label is bounded to the tool names the call actually offered.
A tool name arrives on a **model-supplied** tool call, so a model that invents
names would otherwise mint a Prometheus label per invention; anything not
offered folds into `unknown`.

## Log line

Emitted at `WARNING` from `faultmaven.core.investigation.milestone_engine.generation`,
event name `tool_result_truncated`, with four structured fields:

```json
{"event": "tool_result_truncated",
 "logger": "faultmaven.core.investigation.milestone_engine.generation",
 "level": "warning", "timestamp": "2026-08-18T11:42:45.462943Z",
 "tool": "kb_qa", "original_chars": 8319, "cap_chars": 8000,
 "dropped_chars": 319}
```

(`original_chars` is the formatted, redacted result, the string the cap applies
to. The example is from the run in #1088.)

```bash
# Every clip in a run, as JSON records.
grep tool_result_truncated api.log

# Per-tool clip count and total characters discarded. `dropped_chars` is what
# the cut destroyed, comparable across tools and summable.
grep -h tool_result_truncated api.log \
  | jq -r '[.tool, .dropped_chars] | @tsv' \
  | awk '{n[$1]++; d[$1]+=$2} END {for (t in n) print t, n[t], d[t]}'
```

`WARNING` rather than `INFO`: the event discards content the model was meant to
reason over. It is also the only surface available on a run without
`ENABLE_METRICS` — which is exactly the run the ceiling decision is most likely
to be made from, so the log is the instrument there and the counters are not.

## The load-bearing query

Read the pair, never the numerator alone — a fire count without its denominator
is a leading indicator at best.

```promql
# Per-tool clip rate. This is the number the ceiling decision turns on.
  sum by (tool) (rate(faultmaven_tool_result_truncated_total[24h]))
/ sum by (tool) (rate(faultmaven_tool_result_relayed_total[24h]))
```

```promql
# Is a tool's size distribution pressed against the cap, or comfortably below
# it? A tool at p50 well under 8000 gains nothing from a higher ceiling.
histogram_quantile(
  0.5, sum by (tool, le) (rate(faultmaven_tool_result_chars_bucket[24h]))
)
```

```promql
# How much is being thrown away, not just how often — the share of relayed
# results in each oversize band. A cluster just past the cap is a trim; a long
# tail is a tool producing a different order of magnitude than the cap assumes.
  sum by (tool) (rate(faultmaven_tool_result_chars_bucket{le="+Inf"}[24h]))
- sum by (tool) (rate(faultmaven_tool_result_chars_bucket{le="9000.0"}[24h]))
```

## What these metrics deliberately do not decide

They are read-only and never change what the engine relays. They also do not
argue for raising `TOOL_RESULT_MAX_CHARS`. What raising it would cost has two
halves, and #1088 states one of them incorrectly while omitting the other.

**The tool message costs one turn.** The issue argues the cap must stay low
because a relayed result "enters the conversation history and is re-sent on
every subsequent turn of that case". It is not. `MessageRole` has only `USER`,
`ASSISTANT` and `SYSTEM` — there is no tool role — and the only `"role": "tool"`
construction site is the local `messages` list inside
`_tool_augmented_generate`, rebuilt per call as `[system, prompt]`. A tool
result cannot reach `case_messages`. Inside the turn it is bounded twice: at
most `MAX_TOOL_ITERATIONS` (4) iterations, and `_bound_tool_loop_messages`
elides the oldest tool-exchange groups past the per-call budget (with a marker,
never a silent drop).

**What the model copies into its reply costs a bounded tail across turns.**
`agent_response` is persisted as a case message, and the case's history replays
it: whole for the first `HISTORY_VERBATIM_TURNS` (3) turns, then shortened. That
cost follows what the model chose to write, not the size of the result, and none
of these metrics observe it.

**The paired-constant guard.** `DocumentQATool.SYNTHESIS_MAX_TOKENS`
(`case_evidence_search`'s answers) is sized against this cap in both directions
and pinned by `tests/unit/modules/agent/tools/test_synthesis_budget.py`. That
test **fails by design** if `TOOL_RESULT_MAX_CHARS` is raised on its own. Change
both constants together, or neither.

## The run that was observed

One standalone simulation, when `kb_qa` still relayed an answer a second model
wrote: 3 of 5 `kb_qa` results were cut (540, 655 and 1,249 characters) and none
of 3 `search_file` results. The cap bound one tool, and that tool no longer
returns that text (#3650), so those rates say nothing about it now. Read the
clip rate again before considering the ceiling.
