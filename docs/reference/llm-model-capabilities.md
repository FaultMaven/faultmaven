# LLM Model Capabilities Reference

Provider capability matrix for FaultMaven's LLM routing system. These capabilities affect investigation quality — particularly tool calling, which enables the DA (Detective Agent) tool loop.

## Provider Capability Matrix

| Provider | Tool Calling | Structured Output | Notes |
|----------|-------------|-------------------|-------|
| OpenAI | Yes | STRICT | Full capability |
| Anthropic | Yes | FUNCTION_CALLING | Uses native tool use API |
| Groq | Yes | STRICT (some models) | Model-dependent strict support |
| Fireworks | Yes, except a denylist | BEST_EFFORT | Only `minimax-m2p7` is denylisted |
| Gemini | Yes | BEST_EFFORT | Full capability |
| Cohere | Yes | BEST_EFFORT | Full capability |
| HuggingFace | No | BEST_EFFORT | No DA tool use, degraded investigation |
| Local (Ollama/vLLM) | Transport-dependent | Model-dependent | Assumed on the OpenAI-compatible path; never on Ollama's native `/api/chat` transport |
| OpenRouter | Inherited | Inherited | Depends on underlying model |
| Azure (AI Foundry) | Yes | Inherited from OpenAI | Requests use the resource's OpenAI v1 route. `AZURE_MODEL` is a deployment name; capability is read from it, so name the deployment after its model. `AZURE_API_BASE` takes the resource URL, its `/openai/v1` route or its `/models` URL. The gpt-5.4-mini deployment takes only the default `temperature` (OpenAI's endpoint takes 0.2; measured 2026-11-10): the adapter learns that from the first refusal and omits it from then on |

## Role Routing

Every LLM-calling role can be pinned to its own (provider, model). The role
provider follows `CHAT_PROVIDER` when unset — though `CLASSIFIER_PROVIDER`,
`SYNTHESIS_PROVIDER` and `MULTIMODAL_PROVIDER` now SHIP set (to `gemini`), so
in the default configuration only `DA_PROVIDER`, `KNOWLEDGE_PROVIDER` and
`STRUCTURED_OUTPUT_PROVIDER` follow the anchor. The role's model resolves
`{PROVIDER}_{ROLE}_MODEL` → that provider's `{PROVIDER}_MODEL` — so two roles
on the SAME provider can run different models (e.g. `OPENAI_MODEL` for chat,
a cheaper `OPENAI_CLASSIFIER_MODEL` for the classifier).

| Role env key | Routes which function | Ships as | Notes |
|---|---|---|---|
| `CHAT_PROVIDER` | Everything by default: investigation engine turns, all conversation | `gemini` (the anchor) | A provider ships as the default; a CREDENTIAL never does — boot refuses when the resolved provider's API key is missing |
| `DA_PROVIDER` | Directed Analysis tool loop — the evidence-gathering iterations (`search_file`, `deep_analysis`, KB lookups) inside investigation turns | `CHAT_PROVIDER` | The startup tool-calling gate validates the investigation route's (provider, model) (`resolve_role(llm, "da")`) |
| `STRUCTURED_OUTPUT_PROVIDER` | Schema-bound engine calls (the response-schema tool / structured output) | `CHAT_PROVIDER` | The escape hatch for a best-effort chat provider: force just the schema-bound calls onto a STRICT-capable provider. Without `DA_PROVIDER` it also carries the tool loop, so it then needs tool calling |
| `CLASSIFIER_PROVIDER` | Intent resolver (typed replies vs. offered suggestions) + document triage in knowledge preprocessing | **`gemini`** (pinned, on `gemini-3.5-flash-lite`) | Best-effort models are acceptable here (small, enum-like outputs). A static pin: it does NOT move with `CHAT_PROVIDER`, and needs `GEMINI_API_KEY` regardless of the anchor |
| `SYNTHESIS_PROVIDER` | QA sub-agent answer synthesis — `kb_qa` (one tool, scoped by filters) / `case_evidence_search` (the case-evidence adapter) answers | **`gemini`** (pinned, on `gemini-3.5-flash-lite`) | Best-effort acceptable here too. Static pin, as above. The call declares `reasoning_intent=EXTRACTION`, which caps thinking on any Gemini tier — the shape default alone would not on a pre-3.7 model |
| `KNOWLEDGE_PROVIDER` | Document→runbook conversion (failure-mode analysis + runbook drafting) | `CHAT_PROVIDER` | |
| `MULTIMODAL_PROVIDER` | Visual extractor (image/screenshot analysis in preprocessing) | **`gemini`** (pinned; model = `GEMINI_MODEL`) | Static pin, as above. Needs no model key of its own — every shipped base model is vision-capable. Builds its own client from provider+key+model; does not go through the router. (The extractor itself is a Phase-2 placeholder making no LLM calls yet) |
| `CODE_PROVIDER` | **Nothing — unwired.** The setting and per-task model fields exist and `resolve_role` resolves them, but no code path consumes the route | — | Wire it or remove it; until then it is dead config surface |

Two per-role **model** keys need a caveat the table above does not carry:

- `{PROVIDER}_DA_MODEL` **requires `DA_PROVIDER`.** The investigation tool loop
  passes a per-role model only when a dedicated DA provider exists
  (`milestone_engine.generation.StructuredOutputGenerator._tool_augmented_generate`
  sets `model` only from the turn's DA target, which `DA_PROVIDER` alone
  resolves), so
  setting only `OPENAI_DA_MODEL`
  leaves the base `OPENAI_MODEL` (or the `STRUCTURED_OUTPUT_PROVIDER` model,
  when set) running, silently. Every other role passes its
  model unconditionally. Set `DA_PROVIDER` alongside it — it may name the same
  provider as `CHAT_PROVIDER`.
- `{PROVIDER}_CHAT_MODEL` is **dead config surface**, alongside
  `CODE_PROVIDER`. The field exists, but the registry
  builds each provider with `default_model = {PROVIDER}_MODEL` and no call site
  requests the per-task chat model, so a value here never reaches a provider.
  The boot enforcement-class check judges the chat role by the base
  `{PROVIDER}_MODEL` for exactly this reason.

Comment a pinned key out to make that role follow `CHAT_PROVIDER` again;
`DA_PROVIDER`, `KNOWLEDGE_PROVIDER` and `STRUCTURED_OUTPUT_PROVIDER` ship unset
and already do. Flipping only `CHAT_PROVIDER` therefore moves the
anchor-following roles and leaves the three pins put — which is what makes an
A/B comparison of the anchor a controlled one.

Role routing is **static assignment**, not fallback: an explicitly-set role
provider is routed deterministically (no fallback chain for that call) and
needs its own `*_API_KEY` configured. Startup checks evaluate the resolved
per-role models: tool calling (hard gate, on the investigation route), engine-schema capacity
(hard gate, STRUCTURED_OUTPUT→CHAT), and schema-enforcement class (warning
when investigation/chat resolve to a BEST_EFFORT model; classifier/synthesis
exempt by design).

Provider-wide reasoning knobs (not per-role): `OPENAI_REASONING_EFFORT`
(none|low|medium|high, unset = shape-based defaults) and
`ANTHROPIC_THINKING_MODE` / `ANTHROPIC_THINKING_BUDGET_TOKENS` (`off`, the
default, sends each model its measured OFF control: §"Thinking controls at the
INVESTIGATING call (#1800)"). The
key-by-key reference with defaults is `.env.example` (CI-synced to
`settings.py`).

## Capability Definitions

### Tool Calling

Controls whether the provider can execute the DA tool loop (`_tool_augmented_generate()` in `milestone_engine/engine.py`). When tool calling is unavailable, the investigation falls back to single-shot generation without evidence-gathering tools (`answer_from_kb`, `case_evidence_search`, `search_file`, etc.).

**Impact of no tool calling:**
- No dynamic evidence retrieval during investigation
- LLM must work with only the pre-assembled context
- Lower investigation quality for complex cases

**Detection:** `provider.supports_tool_calling(model)` — checked before entering the tool loop. Runtime failures also caught via `ToolCallingUnsupportedError`.

### Structured Output Capability

Defines how reliably the provider produces valid JSON matching a schema.

| Level | Mode | Description |
|-------|------|-------------|
| `STRICT` | `json_schema_strict` | Guarantees exact schema adherence (field names, types, no extras) |
| `BEST_EFFORT` | `json_object` | Attempts schema adherence via prompt; may rename fields or omit values |
| `FUNCTION_CALLING` | `function_calling` | Uses tools API for structured output |
| `NONE` | `prompt_only` | No structured output support; JSON parsed from natural language |

**Detection:** `provider.get_structured_output_capability(model)` and `provider.get_structured_output_strategy(schema, model)`.

> **Known gap — Fireworks is classified below its actual capability.**
> `FireworksProvider.get_structured_output_capability()` returns `BEST_EFFORT`
> unconditionally, on the stated premise that "Fireworks doesn't currently
> support strict json_schema enforcement". That premise no longer holds for at
> least some models. Measured 2026-08-08 against
> `accounts/fireworks/models/deepseek-v4-flash-0731`:
>
> | Request | Result |
> |---|---|
> | `response_format: {"type": "json_schema", strict: true}` | 200 — returned **exactly** the declared keys, no extras |
> | `response_format: {"type": "json_object"}` | 200 — added an **extra** key outside the schema |
>
> That is precisely the STRICT-vs-BEST_EFFORT distinction, so the engine is
> currently leaving schema enforcement unused on Fireworks and accepting
> prompt-level drift instead. Promoting the classification is a **per-model**
> decision (a strict-capable allowlist mirroring `_TOOL_CALLING_DENYLIST`), not
> a blanket flip — support has to be verified per model before claiming it, and
> the change alters strategy selection for every Fireworks route. Until then the
> matrix row above describes what the code *does*, not the ceiling of what the
> provider *can* do.

### Value constraints, and why the request shape is not what carries them

A STRICT provider enforces types and required keys. Whether it also enforces
**value constraints** — `minimum`/`maximum`, `maxLength`, `pattern` — is a
separate question, and the engine depends on the answer: its `likelihood` /
`confidence` fields are `Field(ge=0, le=1)`, and a model that answers `95`
fails Pydantic. (It 500ed the turn when fm#355 was filed; what it costs now is
at the end of this section.)

FaultMaven used to strip those keywords twice on the way out —
`to_strict_schema` dropped them as "descriptive", and
`GeminiProvider._GEMINI_UNSUPPORTED_FIELDS` dropped them again. fm#355 proposed
recovering enforcement by routing the schema tool through Gemini's
`response_schema` instead of function calling. That cannot work, for a reason
worth recording:

> **The Gemini API uses one `Schema` message for both request shapes.**
> `generationConfig.responseSchema` and `FunctionDeclaration.parameters` are
> both `$ref: Schema` in the v1beta discovery document (revision 20260917,
> `https://generativelanguage.googleapis.com/$discovery/rest?version=v1beta`),
> whose properties are: `anyOf, default, description, enum, example, format,
> items, maxItems, maxLength, maxProperties, maximum, minItems, minLength,
> minProperties, minimum, nullable, pattern, properties, propertyOrdering,
> required, title, type`. The two shapes accept exactly the same vocabulary, so
> switching between them enforces nothing extra. What the schema *contains* is
> the only lever.

There is a second reason the routing change is not available on the request
shape the engine sends. `_tool_augmented_generate` uses `tool_choice:
"required"`, which the adapter maps to `functionCallingConfig.mode: ANY`, on
every iteration that offers only the schema tool and on every Directed Analysis
turn. Measured 2026-09-17 against `generateContent`:

| model | `tools` + `responseSchema`, AUTO | + `mode: ANY` |
|---|---|---|
| gemini-3.7-flash | 200 | **400** `Forced function calling (ANY mode) with a response mime type: 'application/json' is unsupported` |
| gemini-3.5-flash | 200 | **400** same |
| gemini-2.5-flash | **400** `Function calling with a response mime type: 'application/json' is unsupported` | 400 same |

Combining them at all is Gemini-3-only and documented as Preview
(<https://ai.google.dev/gemini-api/docs/structured-output>, "Structured outputs
with tools"); forcing a tool call alongside a JSON response mime type is
refused on every model tested.

`type` itself is enforced identically on both shapes — the int-where-string
case in fm#355's opening example does not reproduce on either
(`'new_index_1'`, 3/3 each, gemini-3.7-flash and gemini-3.5-flash). The
`IdRef` before-validator from PR #354 is what covers that class.

Measured 2026-09-17 with the keywords restored:

| Provider / model | `minimum`/`maximum` | `maxLength` |
|---|---|---|
| gemini-3.7-flash | enforced (`0.95`, 3/3; `95` when stripped) | honoured to 500, ignored at 1000 |
| gemini-3.5-flash | enforced (`0.95`, 3/3) | honoured to 500, ignored at 1000 |
| gemini-3.5-flash-lite | enforced (`0.95`, 3/3) | not measured |
| gpt-4o-mini | accepted | enforced (20 → 20 chars) |
| gpt-5.6-luna | accepted | enforced |
| groq `openai/gpt-oss-20b` | enforced (`0.95`) | enforced (20 → 16 chars) |

Two consequences:

- `maxLength` is a **guide, not a stop**, on Gemini. Client-side length
  handling stays load-bearing; do not remove it on the strength of the schema.
- `uniqueItems` is rejected outright by OpenAI (`'uniqueItems' is not
  permitted`) and absent from Gemini's `Schema`, so it stays stripped — as do
  `additionalProperties`, `const`, `oneOf`, `exclusiveMinimum`/`Maximum` and
  `$schema`. (`const`'s constraint survives as a one-member `enum`.)

All six engine schemas are still accepted by gemini-3.7-flash,
gemini-3.5-flash, gemini-3.5-flash-lite (both request shapes), gpt-4o-mini and
gpt-5.6-luna with the constraints present; DIAGNOSIS grows 34,767 → 35,146
bytes, which does not approach the constrained-decoding ceiling behind
`_SCHEMA_CAPACITY_DENYLIST_PREFIXES`. Groq's free tier refuses a schema that
size on TPM (10,071 tokens against an 8,000 limit) **before and after**, so it
is unmeasured there rather than changed.

Where the bound is **not** enforced — FUNCTION_CALLING and BEST_EFFORT
providers — the engine decides what an out-of-range confidence costs, by the
field's role and never by its value (fm#1502,
`core/investigation/confidence_repair.py`):

| Role | Fields | Out-of-range value |
|---|---|---|
| ADD-shaped (no prior value) | `HypothesisToAdd.likelihood`, `EvidenceToAdd.likelihood`, `EvidenceConclusion.confidence`, `RootCauseConclusionUpdate.likelihood` | `(1, 100]` is read as a percentage (`90 → 0.90`) and a `bool` coerced to `1.0`/`0.0`; anything else prunes **that record only** — for the single-object row, the `root_cause_conclusion` sub-object is nulled |
| UPDATE-shaped (absence means "keep") | `HypothesisUpdate.likelihood`, `milestones.root_cause_likelihood`, `working_conclusion.likelihood` | the field is dropped; the record and the stored value stand |
| Links | `NodeEvidenceLinkToAdd` / `HypothesisEvidenceLinkToAdd` `.stance_confidence` | set aside by validation, decided at ingest: a new link — or a re-emission that flips the stance, whose stored value is confidence in the other claim — is rescaled or coerced, otherwise **not written** (neither the `1.0` a new link's absence means nor the flipped stance's stored value may stand in); a re-emission at the same stance keeps its stored value |

An OMITTED link confidence follows the same new-versus-re-emitted rule: a
re-emission at the same stance keeps its stored value (on a hypothesis link the
`1.0` default used to overwrite it), and a new link or a stance flip gets full
confidence. The bound stays in the emitted schema — the repair runs beside it,
never instead of it. Every action is counted on `faultmaven_schema_field_repairs_total`
(`schema`, `field`, `action`) and noted on the turn's `validation_repairs`, and
a body whose only defects were repaired counts as `repaired` rather than
`clean` on `faultmaven_schema_validation_total`, so the schema-validity rate
does not report a rewritten body as one the model got right.

## Known Model-Specific Behaviors

### Fireworks tool-calling denylist

`FireworksProvider.supports_tool_calling()` returns `True` for every model
**except** those in `_TOOL_CALLING_DENYLIST`, which currently holds exactly one
entry: `accounts/fireworks/models/minimax-m2p7` (forced tool use times out at
the 180s Fireworks timeout — 2026-05-20 Run 7 post-mortem).

The denylist is a *pre-check* optimisation, not the safety net: it skips the
tool-augmented path for models with a known, reproducible incompatibility so
the engine doesn't pay for the first failure every turn. One-off or transient
incompatibilities are meant to fall to the Layer-2 runtime fallback
(`ToolCallingUnsupportedError`). Add a model only after observing **repeated**
failures for it, in production or reproducible eval runs.

**DeepSeek is not denylisted.** Older DeepSeek releases (V2, R1) emitted
proprietary tool-calling tokens (`<｜tool▁calls▁begin｜>`) that Fireworks'
OpenAI-compatible tools API rejected with `400 invalid_request_error`; **V3 and
later support OpenAI-compatible tool calling** and are routed through the tool
loop like any other model. This section previously claimed
`supports_tool_calling()` returned `False` for all DeepSeek models on
Fireworks — that has not been true since the V2/R1-era block was lifted.

### Gemini 3.6/3.7 API surfaces (version-gated in the adapter)

The Gemini `generateContent` surface was reduced in TWO measured steps
(every boundary measured live 2026-08-26 against `gemini-3.5-flash`,
`gemini-3.6-flash` and `gemini-3.7-flash`). `GeminiProvider` gates each step
by model version — the same prefix-parse pattern as the 3.x thinking cap —
so requests to 3.5-generation models are byte-for-byte unchanged (the full
classic shape measured working end-to-end there).

**At 3.6 — the functionResponse shape** (`_uses_36_function_response_surface`,
`(major, minor) >= (3, 6)`):

- The classic `role: "function"` tool-result turn is **rejected** (`400 Role
  'function' is not supported. Please use a valid role: SYSTEM, SYSTEM_1,
  USER, ASSISTANT, DEVELOPER, CONTEXT, USER_CONTEXT, MODEL…`). The adapter
  sends tool results as `role: "user"` turns there.
- The API issues `functionCall.id` (from 3.5 already); the adapter adopts it
  as `ToolCall.id` and echoes it on the matching `functionResponse` alongside
  `name` (the 3.7 migration guide's "call_id"; the REST field is `id`).
  Accepted from 3.6 (measured; optional there), mandatory per the 3.7 guide —
  one new wire shape covers both.

**At 3.7 — the rest** (`_uses_37_api_surface`, `>= (3, 7)`):

- **Sampling params removed** — `temperature` / `topP` / `topK` are omitted
  from 3.7+ requests (logged once per provider instance; 3.5/3.6 measured
  still accepting them, so they keep receiving them). `stopSequences` and
  `maxOutputTokens` remain.
- **`thinkingLevel` is the only reasoning knob** and server-defaults to
  `medium`. The adapter pins the lowest accepted level (`low`; `minimal` →
  `400 Thinking level MINIMAL is not supported`) on **every** 3.7+ call
  shape — plain chat included, unlike the 3.x cap which is structured-only.
  Rationale: the chat/investigation path wants high intelligence with
  little/no reasoning at low latency, and thinking tokens bill at the full
  output rate. A caller-declared `reasoning_intent=INFERENCE` lifts the cap
  (structured calls still require `min_output_tokens`, same as 3.x).
- **No prefilled model turns** (`400 Requests ending with a model turn are
  not supported`) — warned about and left for the API to reject (nothing in
  the engine produces one).
- **`candidateCount`** was never sent by the adapter; 3.7 rejects it (`400
  Multiple candidates is not enabled for this model`; pinned by test).

`gemini-3.7-flash` pricing is INTRODUCTORY through 2026-12-31 ($0.75/$3.75
per 1M in/out; standard $1.50/$7.50 from 2027-01-01) — a dated change in the
model spec file (`config/llm_model_spec.toml`).

### Anthropic request shape (version-gated in the adapter)

The newest Claude models reject two parts of the request `AnthropicProvider`
used to send every model (#1695). Measured live 2026-09-28, one request per
cell, no other parameter varied. A cell marked "docs" comes from the model
docs, and "—" was not measured:

| model | `temperature` (0.7, 0.3 or 0.0) | `tool_choice: any` | `tool_choice: auto` |
|---|---|---|---|
| `claude-sonnet-4-6` | ok | ok | ok |
| `claude-haiku-4-5` | ok | ok | ok |
| `claude-sonnet-4-5` | (docs: ok) | ok | ok |
| `claude-opus-4-6` | ok | ok | — |
| `claude-opus-4-7` | **400** | ok | — |
| `claude-opus-4-8` | **400** "`temperature` is deprecated for this model." | ok | ok |
| `claude-opus-5` | **400** | ok | ok |
| `claude-sonnet-5` | **400** | ok | ok |
| `claude-fable-5` | **400** | ok | — |
| `claude-opus-5-5` | **400** | **400** "tool_choice: type "tool" and "any" are not supported for this model." | ok |
| `claude-fable-5-1` | **400** | **400** | ok |

Anthropic's model docs list `claude-mythos-5-1` with Opus 5.5 and Fable 5.1
as rejecting forced tool use. The mythos entries below rest on those docs
alone: `claude-mythos-5` and `claude-mythos-5-1` are not served to the key
that measured the rest. The Models API reports neither property: its
`capabilities` cover batch, citations, effort, structured_outputs and
thinking. So the gate is a model-family rule, as it is for Gemini above.

The adapter parses `claude-<family>-<major>[-<minor>][-<yyyymmdd>]`
(`_claude_version`; `claude-opus-4-20250514` is 4.0,
`claude-haiku-4-5-20251001` is 4.5) and holds, per family, the **last version
measured to accept** each property. Every entry is measured except mythos's,
marked "docs":

| property | opus | sonnet | haiku | fable | mythos |
|---|---|---|---|---|---|
| `temperature` sent (`_SAMPLING_ACCEPTED_THROUGH`) | 4.6 | 4.6 | 4.5 | — | — |
| forced `tool_choice` sent (`_FORCED_TOOL_CHOICE_ACCEPTED_THROUGH`) | 5.0 | 5.0 | 4.5 | 5.0 | 5.0 (docs) |
| `budget_tokens` (`enabled` thinking) accepted (`_BUDGET_TOKENS_ACCEPTED_THROUGH`) | 4.6 | 4.6 | 4.5 | — | — |
| `adaptive` thinking rejected (`_ADAPTIVE_THINKING_REJECTED_THROUGH`) | 4.5 | 4.5 | 4.5 | — | — |

A model accepts a property only when its family has an entry and its version
is at or below it (the `adaptive` row inverts this: a model accepts `adaptive`
unless it is at or below the entry). Otherwise:

- **`temperature` is omitted** from the request.
- **Forcing is put into words.** A `tool_choice="required"` (or a native
  `{"type": "any"}` / `{"type": "tool", "name": X}`) is sent as
  `{"type": "auto"}`, keeping a native dict's other keys such as
  `disable_parallel_tool_use`. A named `{"type": "tool", "name": X}` also
  narrows the offered tools to X when X is among them. A sentence follows as a
  separate trailing text block of `system`: ``Respond by calling the `<name>`
  tool.`` when the forcing names a tool or exactly one tool is offered, else
  `Respond by calling one of the provided tools; do not reply in plain text.`
  The sentence is a function of the offered tools, so it changes exactly when
  the tool set does. The block trails the cached system block, so the cached
  prefix is unchanged. It sits in `system` rather than in a message because
  the tool loop resends its message list on every iteration.
- **The reply is also written as text under adaptive thinking (#3258).** On
  `claude-opus-5-5` and `claude-sonnet-5-5` under adaptive, a schema answer
  sent under the multi-tool sentence carries a text block before the tool
  call, holding the same reply as the tool's `agent_response`. Measured
  2026-12-03/04 on the captured request of the #3238 tables below, with a
  one-off script (not committed). Under the multi-tool sentence it did so in
  16 of 16 schema answers: equal length in the 14 on opus-5-5 at adaptive,
  adaptive + medium and adaptive + low (#3243), and byte-identical in one call
  each on opus-5-5 at adaptive + low and sonnet-5-5 at adaptive + medium.
  Rewording did not remove it, in 5 of 5 calls (opus-5-5 at adaptive + low,
  sonnet-5-5 at adaptive + medium), all byte-identical. One sentence said that
  text outside a tool call is discarded and never shown (2 calls on opus-5-5,
  1 on sonnet-5-5). The other added that the reply is the schema tool's
  `agent_response` field (2 calls on opus-5-5). Output tokens showed no
  visible effect: opus-5-5 gave 4809–5978 under them, against 5095 under the
  shipped sentence and 4743–6090 across the five #3243 adaptive + low calls;
  sonnet-5-5 gave 5232 against 5248. With thinking off (`effort: low`, sent
  under the default `off` mode), the one call per model whose content blocks
  were recorded answered with `tool_use` alone (the #1800 table below, on its
  own request, and the #3238 table).

  Nothing is lost: when a reply carries the schema tool call, the engine reads
  only that call's arguments, and the text beside it is dropped. The cost is
  the duplicate's output: an estimated 12–15% (rounded) of each call's output
  tokens in this round's 7 calls (from its characters at about 4 per token).
  No call measured at the efforts adaptive sends (#3243: low on opus-5-5,
  medium on sonnet-5-5) was cut. Not measured: `claude-fable-5-1` (its
  answering call has no cell, below), the named-tool sentence, which a call
  offering one tool sends (the single shot, the tool loop's schema-only
  iteration), and a `tool_choice="auto"` turn, which carries no sentence.
- **`auto` asks; it does not force.** A reply can still carry no tool call.
  The engine decides from the reply (#1755): a forced call's reply with no tool
  call, whose stop reason is neither `MAX_TOKENS` nor `CONTENT_FILTER` (with no
  stop reason, whose body does not read as cut), is forcing that did not hold.
  On the single-shot FUNCTION_CALLING path such a reply, unless its text is
  itself the JSON answer, gets at most one re-ask per structured call (#662's
  minimal-prompt degrade is a call of its own): the reply echoed (bounded at
  `TOOL_RESULT_MAX_CHARS`, none when blank) and the tool loop's instruction to
  call the schema tool. Every other single-shot strategy is unchanged. On a forced (DA) tool-loop iteration whose next iteration is not
  the final one, on every provider (a no-tool reply under Gemini's `mode: ANY`
  is the same fact), the first such reply is nudged with every tool still
  offered (a blank reply is not echoed; its nudge is its own user turn), and a
  second consecutive one gets the schema-only iteration (`force_schema_next`).
  Only a final or force-schema iteration reaches the loop's "provider ignored
  `tool_choice=required`" path. The startup structured-output advisory reads
  `AnthropicProvider.forced_tool_choice_enforced()` and warns that the schema
  tool is requested by instruction, not enforced, unless an enforcing
  `STRUCTURED_OUTPUT_PROVIDER` carries the role's schema-bound calls, which it
  logs at INFO.
- **Thinking is not refused.** With `ANTHROPIC_THINKING_MODE=adaptive`, the
  "thinking refused under forced tool use" rule applies only where forcing is
  actually sent. A model above the forcing ceiling runs `auto` and carries
  thinking.

**Default for an unknown id.** An unparseable id (`claude-mythos-preview`)
or a version above its family's ceiling (`claude-opus-6`) takes the current
shape: no temperature, and `auto` plus the instruction. Every measured model
accepts that shape, so an unknown model never 400s on these two parameters.
The cost is losing sampling and forcing on an unknown *old* model. Raise a
ceiling only after measuring the property on the new version. The adapter
logs each unparseable id once as a WARNING, and each parsed model above a
ceiling once at INFO, naming what it drops. The thinking shape is the
exception: no shape is accepted by every model, so an unparseable id is sent
the configured `ANTHROPIC_THINKING_MODE`, and a parsed id above its ceiling is
sent `adaptive` (#1756).

`strict: true` is not sent on the schema tool. Strict tool use requires
`additionalProperties: false` on every object and rejects
`minimum`/`maximum`/`maxLength`. Of the six engine schemas as
`pydantic_to_openai_tools` builds them, none carries `additionalProperties:
false` and five carry those constraints. Even made compatible, the four
`InvestigationResponse_*` schemas exceed Anthropic's grammar limits: the docs
allow 24 optional and 16 union-typed parameters per request, and these schemas
have 61–97 and 57–90. The owner accepted the gap (#1116).

**Thinking shape.**

The `thinking` shape is also a property of the model (#1756). Measured live
2026-09-29 with one tool, `tool_choice: auto`, `max_tokens` 2048, and only the
shape varied (`enabled` with `budget_tokens` 1024, or `adaptive`):

| model | `enabled` | `adaptive` |
|---|---|---|
| `claude-haiku-4-5`, `claude-sonnet-4-5`, `claude-opus-4-5` | 200 | **400** "adaptive thinking is not supported on this model" |
| `claude-sonnet-4-6`, `claude-opus-4-6` | 200 | 200 |
| `claude-opus-4-7`, `-4-8`, `claude-opus-5`, `claude-sonnet-5`, `claude-fable-5`, `claude-opus-5-5`, `claude-sonnet-5-5`, `claude-fable-5-1` | **400** "`thinking.type.enabled` is not supported for this model. Use `thinking.type.adaptive`" | 200 |

`ANTHROPIC_THINKING_MODE=enabled` is therefore sent as `adaptive` on a model
that rejects `budget_tokens`, and `adaptive` as `enabled` (with the configured
budget) on a model that rejects adaptive, each with one WARNING per model id
and mode per process. The substituted shape's own guards apply.

**Thinking controls at the INVESTIGATING call (#1800).**

Measured 2026-10-02 by `scripts/anthropic_thinking_controls.py`. Each call
replays a real INVESTIGATING request (case at turn 6, schema
`InvestigationResponse_Diagnosis`, `max_tokens` 8000, about 154k characters
with six tools) built offline by the API for that model, with no network I/O.
The provider's per-model `tool_choice` is unchanged (`any` on Opus 5; `auto`
plus the forcing sentence on Opus 5.5 and Fable 5.1, which 400 on forced tool
use). At the time no model got a `thinking` key under the default
`ANTHROPIC_THINKING_MODE=off`; only the control under test varies. Each call
was sent once, in table order. Per model, `omitted` ran first and wrote the
prompt cache, and later variants may have read it, so the elapsed differences
are not attributable to the control alone.

| model | control | content blocks | output tokens | of which thinking | visible | elapsed |
|---|---|---|---|---|---|---|
| `claude-opus-5` | omitted (`off` before #1800) | `tool_use` | 3844 | 0 | 3844 | 42 s |
| `claude-opus-5` | `output_config.effort: low` | `tool_use` | 2495 | 0 | 2495 | 30 s |
| `claude-opus-5` | `thinking: {type: disabled}` | `tool_use` | 3356 | 0 | 3356 | 35 s |
| `claude-opus-5-5` | omitted (`off` before #1800) | `thinking`, `text`, `tool_use` | 5397 | 1206 | 4191 | 49 s |
| `claude-opus-5-5` | `output_config.effort: low` | `tool_use` | 1948 | 0 | 1948 | 21 s |
| `claude-fable-5-1` | omitted (`off` before #1800) | `thinking`, `tool_use` | 5463 | 1720 | 3743 | 67 s |
| `claude-fable-5-1` | `output_config.effort: low` | `thinking`, `tool_use` | 4124 | 893 | 3231 | 52 s |

- **Opus 5:** with forced `tool_choice: any` there is no thinking under any of
  the three controls, so omitting `thinking` already holds at this call.
  `{type: disabled}` is accepted (200). `effort: low` cut output by about 35%.
- **Opus 5.5:** omitting `thinking` runs adaptive; the model's documented
  default effort is `medium` (not observed by this run). It gave 1206 thinking
  tokens plus a `text` block. `effort: low` gives no thinking and about a third
  of the output.
- **Fable 5.1:** `effort: low` halves thinking (1720 to 893) but does not
  remove it; no measured control turns thinking off. On this turn `max_tokens`
  8000 held (5463 used with `thinking` omitted), but only one turn was
  measured: a larger INVESTIGATING turn recorded on #1800 (2026-09-29, about
  50k input tokens) hit `max_tokens` 8000 on Fable 5.1 with about 954 visible
  tokens, so that headroom is not general.

**Sonnet 5.5 (#3238).** Measured 2026-12-03 on the captured iteration-0
request of an INVESTIGATING turn that had failed live (schema
`InvestigationResponse_Diagnosis`, `max_tokens` 8000, about 70k input tokens,
six tools, `tool_choice: auto` plus the forcing sentence), built offline by the
API on `main` with every outbound socket blocked by a scratch harness (not
committed, like #1800's), and sent with a one-off script, one call per control
in table order. The first call and the third (whose `thinking` key changed the
cached prefix) wrote the prompt cache and the second read it, so the elapsed
figures are not attributable to the control alone.

| model | control | content blocks | output tokens | of which thinking | stop | elapsed |
|---|---|---|---|---|---|---|
| `claude-sonnet-5-5` | omitted (`off` before #3238) | `thinking`, `text`, `tool_use` (cut) | 8000 | 3643 | `max_tokens` | 57 s |
| `claude-sonnet-5-5` | `output_config.effort: low` | `tool_use` | 1615 | 0 | `tool_use` | 12 s |
| `claude-sonnet-5-5` | `thinking: {type: between_tools}` | `text`, `tool_use` ×2 (`search_file`) | 243 | 0 | `tool_use` | 4 s |

- Omitting `thinking` runs adaptive; the model's documented default effort is
  `high` (not observed by this run). The model docs call omission and
  `thinking: {type: adaptive}` equivalent, so this row is also what a tool
  call under `ANTHROPIC_THINKING_MODE=adaptive` sent before #3243 gave it an
  effort (below).
  Thinking took 46% of the cap, and a 2,746-character `text` preamble went
  beside it, so the schema answer was cut. The live turn then failed: the doubled-cap retry did not fit what was
  left of the turn.
- `effort: low` gave no thinking and the whole answer at about a fifth of the
  output on this call. Repeated, it thought on 2 of 5 calls (below): it lowers
  thinking without removing it, as on Fable 5.1.
- `between_tools`, the model's documented off switch, answered with two
  `search_file` calls instead of the schema answer, so its tokens and time are
  not comparable with the other rows. The difference is in the answer as well
  as the thinking: `effort: low` went straight to a diagnosis, as the omitted
  arm did, while `between_tools` gathered evidence first. The model docs list
  adaptive thinking at low effort first and `between_tools` second as ways
  to turn thinking down; the Sonnet 5 notes add that higher effort shows more
  tool use. Which one investigates better at this call is unmeasured (one
  call each; #3244).
- Why `effort: low` and not `between_tools`: it is outside `thinking`, so it
  is sent under the adapter's rule that withholds a `thinking`-key OFF control
  beside echoed thinking blocks (#1800, made for opus-5's `disabled`). That
  rule is the adapter's, not the API's: the model docs have `between_tools`'
  own blocks passed back unchanged. Effort low keeps adaptive thinking on, so
  echoed blocks remain valid beside it; that pairing was not measured on a
  later iteration, and neither was adaptive at effort `medium`.

**Repeated, five calls per control (#3243, #3244).** Measured 2026-12-03 on
the same captured request, sent with a one-off script (not committed): five
calls per control, the controls interleaved, none retried. The first
`effort: low` call and the first `between_tools` call wrote the prompt cache;
every other call read it.

| control | cut at 8000 | output tokens | of which thinking | first move | elapsed |
|---|---|---|---|---|---|
| `thinking: {type: adaptive}` (what `ANTHROPIC_THINKING_MODE=adaptive` sent before #3243) | 4 of 5 (the fifth stopped at 7947) | 7947–8000 | 3136–4190 | the schema answer | 51–55 s |
| `thinking: {type: adaptive}` + `output_config.effort: medium` | 0 of 5 | 4804–5348 | 1232–1711 | the schema answer | 31–34 s |
| `output_config.effort: low` (thinking off) | 0 of 5 | 1603–4838 | 0 on 3 calls, 865–1124 on 2 | the schema answer | 11–32 s |
| `thinking: {type: between_tools}` | 0 of 5 | 114–210 | 0 | `search_file` (1–2 calls) | 1.5–2.2 s |

- Adaptive at the model's default effort was cut on 5 of the 6 calls of this
  request (with the single call above). At `medium` every call fit, using up
  to about two thirds of the cap.
- `effort: low` lowers thinking rather than removing it on this model too,
  as on Fable 5.1: the single call above happened to think 0.
- On this request `effort: low` answers at once and `between_tools` gathers
  evidence first, on every call. Which gives the better final answer is not
  measured by this table (#3244).
- The model also called a tool it was not given, `suggested_follow_ups`,
  beside the schema answer on 3 of the 20 calls; the engine reads the schema
  answer.

**What adaptive sends (#3243, shipped).** A tool call under
`ANTHROPIC_THINKING_MODE=adaptive`, or under `enabled` on a model that rejects
`budget_tokens` (sent as adaptive), carries `thinking: {"type": "adaptive"}`
plus the effort measured for its exact model (`_ADAPTIVE_EFFORT` in
`providers/anthropic.py`), merged into any `output_config` already in the
body:

| model | adaptive thinking is sent with |
|---|---|
| `claude-sonnet-5-5` (any date suffix) | `output_config: {"effort": "medium"}` |
| `claude-opus-5-5` (any date suffix) | `output_config: {"effort": "low"}`, the effort its thinking-off control sends. Adaptive + low still thinks (719–1188 thinking tokens, below); thinking omitted + low was not run on this request |
| every other model, `claude-fable-5-1` and an unparseable id included | no effort: thinking is bounded only by `max_tokens`, and a cut answer has only the doubled-cap retry, which runs where it fits the turn (#3238). A WARNING once per model per process, and `llm_adaptive_effort_measured: false` on `GET /admin/config/status`, naming the roles and the model |

`medium` was measured at `max_tokens` 8000 on one request; a smaller cap is
not covered. `low`, the effort sonnet-5-5's thinking-off control sends, was
not run with adaptive on it.

**Opus 5.5 and Fable 5.1, five calls per control (#3243).** Measured
2026-12-03/04 on the same captured request (iteration 0, `max_tokens` 8000),
with a one-off script (not committed), the controls interleaved, none retried:

| model | control | cut at 8000 | thinking tokens | first move | elapsed |
|---|---|---|---|---|---|
| `claude-opus-5-5` | `thinking: {type: adaptive}` | 4 of 5 | 2420–3279 | the schema answer (one call: `search_file`, 13 s) | about 66 s |
| `claude-opus-5-5` | adaptive + `effort: medium` | 5 of 5 | 2592–4082 | the schema answer | about 66 s |
| `claude-opus-5-5` | adaptive + `effort: low` | 0 of 5 | 719–1188 | the schema answer (4743–6090 output tokens) | 37–49 s |
| `claude-fable-5-1` | `thinking: {type: adaptive}` | 0 of 5 | 3841–5208 | `search_file` (1–3 calls) | 51–73 s |
| `claude-fable-5-1` | adaptive + `effort: medium` | 0 of 5 | 2769–3796 | `search_file` (1 call) | 40–52 s |

- On opus-5-5 `medium` does not bound the call. Each cut call wrote its
  answer twice, as a text block and as the schema tool's `agent_response`,
  and its schema answer lacked `state_updates`; thinking is one of several
  contributors. The duplicate answer is #3258.
- Fable 5.1 gathered evidence on every call, so its answering call, which
  writes the schema answer, is not measured: it has no cell.

`{type: disabled}` is a 400 on Opus 5.5 and Fable 5.1 ("`thinking.type.disabled`
is not supported for this model. Use `thinking.type.adaptive` and
`output_config.effort` to control thinking behavior", recorded on #1800).

**What thinking off sends (#1800, shipped).** A thinking-off request is
every tool-less call, whatever `ANTHROPIC_THINKING_MODE` is, and every tool
call under `off` (the default), an unknown mode, a starvation guard or the
forced-tool refusal. It carries the control measured for its exact model
(`_THINKING_OFF_CONTROL` in `providers/anthropic.py`, keyed by the parsed
family and version, not by a ceiling):

| model | thinking off is sent as |
|---|---|
| `claude-opus-5` (any date suffix) | `thinking: {"type": "disabled"}`, or no key when the history echoes thinking blocks |
| `claude-opus-5-5`, `claude-fable-5-1`, `claude-sonnet-5-5` (any date suffix) | `output_config: {"effort": "low"}`, merged into any `output_config` already in the body |
| through `claude-opus-4-8`, `claude-sonnet-4-6` and `claude-haiku-4-5`, and every Claude 3 id (`claude-3-7-sonnet-20250219`, OpenRouter's `claude-3.7-sonnet`) | no `thinking` key, which is off: thinking is opt-in on these models (model docs, not measured; `claude_thinking_is_opt_in`) |
| every other model, an unparseable id included | no `thinking` key (it may still think) |

A sending role on a model in the last row is warned at startup and reported
on `GET /admin/config/status` as `llm_thinking_off_delivered: false`, naming
the roles and the model (#3238). Until its control is measured, the model's
thinking counts against the output cap and the turn budget unnoticed, as it
did on `claude-sonnet-5-5`. The roles judged are the ones that send, on the
model their calls send to (`config/thinking_off.py`): chat on the base
`ANTHROPIC_MODEL`, investigation on the tool loop's route,
`structured_output` on `STRUCTURED_OUTPUT_PROVIDER` whenever it is set (the
single shot and the no-tools fallback send there even beside a
`DA_PROVIDER`), and classifier, synthesis and knowledge. Only Claude models
are judged; `true` makes no claim about another provider's thinking. A Claude
model routed through OpenRouter (`anthropic/*`) is sent no control at all, so
it is reported unless thinking is opt-in on it. A call whose history echoes
thinking blocks is outside the field: on `claude-opus-5` its `disabled` is
withheld there and no key is sent.
A check that cannot run reports `false`, "Cannot be checked".

An entry moves only on a measured cell: an unmeasured control could 400 every
call, and omission never 400s. Every entry is above the sampling ceiling, so
no OFF control is sent beside a `temperature`, and the only entry on a model
that accepts forced tool use is the measured Opus 5 pairing. `disabled` is
withheld when an assistant turn in the request echoes `thinking` or
`redacted_thinking` blocks (a tool loop under `adaptive` whose forced
iteration is refused thinking): Anthropic rejects echoed thinking blocks on a
call without thinking enabled, and that pairing was never measured, so such
a call is sent no key, as before #1800. `effort: low` keeps adaptive thinking
on, so echoed blocks stay valid beside it.

**An echoed thinking block is bound to the `system` and `tools` it was made
under (#3253).** Measured 2026-12-03 on `claude-sonnet-5-5` (#3244 round 3):
the tool loop's schema-only iteration offers only the schema tool, and above
the forcing ceiling its trailing instruction then names that tool, so both
differ from the iterations whose blocks it echoes. The API answered 400
"Invalid `signature` in `thinking` block. The block is bound to a different
conversation ... The `system` prompt and the `tools` list both differ". The
adapter stamps each reply that carries thinking with a digest of the `system`
and `tools` it sent (`thinking_binding` in `provider_metadata`), and removes the
thinking blocks of any echoed turn whose stamp differs from the request being
sent; the turn keeps its text and `tool_use` blocks. Removal is the remedy the
error names; the alternative it names, `thinking.block_binding`, needs a beta
header and is not sent. A turn with no stamp is echoed as it is.

Measured live 2026-12-03 on `claude-sonnet-5-5`, the captured refused request
(three calls): unstripped at `effort: low` (the shipped thinking-off shape) was
refused 400 the same way, so the shipped path reaches it whenever low still
thinks; stripped, it was accepted at `effort: low` and at `adaptive` +
`effort: medium`, each answering with the schema tool. The digest reads only
`system` and `tools`, so a refusal it did not predict is answered by one
re-send without the echoed thinking of every turn that holds other content;
a second refusal is raised, as is the first when no such turn holds any.

The control lowers thinking rather than removing it where the model allows
no more: on Fable 5.1, `effort: low` gave 893 thinking tokens at the measured
turn, on Sonnet 5.5 865–1124 on 2 of 5 calls, and an unmeasured model may
still think. So a starvation guard
guarantees that the starvable configuration is never sent, not that the
downgraded call cannot think. `adaptive` and `enabled` tool-call requests do
not carry it (adaptive carries its own effort where measured, above). The
forced-tool refusal stays specific to them, so a forced Opus 5
call refused thinking sends `disabled` beside `tool_choice: any`, the measured
cell. Each response reports `usage.output_tokens_details.thinking_tokens` as
`LLMResponse.thinking_tokens` (`None` when the API sends no integer; a part of
`output_tokens`, never added to it), carried by the per-call `llm_call`
DEBUG record in `infrastructure/llm/metering.py`; the adapter logs the
control it sent at DEBUG.

### OpenAI reasoning families: what the request shape keys on

`OpenAIProvider` (and `AzureProvider`, which inherits it) chooses the request shape from the model name. A family missing from these tables does not fail loudly everywhere: it loses its schema enforcement and its reasoning cap without warning. So a new family is added only after a probe.

| Table | Decides | Families |
|---|---|---|
| `_STRICT_MODEL_INDICATORS` | strict `json_schema` (STRICT) | … `gpt-5`, `gpt-6`, o1/o3/o4 |
| `_COMPLETION_TOKENS_MODEL_FAMILIES` | `max_completion_tokens`, and whether `reasoning_effort` is sent at all (`_caps_reasoning_effort`) | `gpt-5`, `gpt-6`, o1/o3/o4 |
| `_DEFAULT_REASONING_MODEL_FAMILIES` | the model reasons by default: no `temperature`; `reasoning_effort: "none"` on every tool call; plain calls capped at `"none"` | `gpt-5.6`, `gpt-6-luna` |

Probe of an Azure deployment of `gpt-6-luna-2026-09-22`, named `gpt-6-luna-1`, run on 2026-11-14:
- **Token cap:** 400 on `max_tokens`.
- **Temperature:** 400 on `temperature: 0.2` ("only the default (1)").
- **Reasoning effort:** accepts `none`, `low`, `medium`, `high` and `xhigh`; 400 on `minimal`.
- **Tools:** 400 unless `reasoning_effort` is `"none"`.
- **Schemas:** strict `json_schema` accepted.
- **Default reasoning:** reasons when no effort is sent.

Its context window and rates are in the model spec file (`config/llm_model_spec.toml`): `gpt-6-luna` has 922,000 max input tokens of a 1,050,000 total, and its rates under `openai` and `azure` are ($0.10 in, $0.50 out, $0.01 cache read, $0.125 cache write per 1M tokens, short-context tier).

### OpenAI prompt-cache breakpoints (GPT-5.6+)

From GPT-5.6, OpenAI (Azure included) matches the prompt cache only at message ends and at explicit `prompt_cache_breakpoint`s. A `cache_prompt` request to any `gpt-<major>[.<minor>]` id at or above 5.6 (`_PROMPT_CACHE_BREAKPOINT_FLOOR`) gets one at `CACHE_BOUNDARY`; a refusal is re-sent without it and remembered per model; OpenRouter and HuggingFace never send it (`_SENDS_PROMPT_CACHE_BREAKPOINTS`). Probe of the Azure deployment `gpt-6-luna-1`, 2026-11-17, two consecutive investigation turns whose text differs only after the boundary, a fresh nonce per arm:

| Arm | Turn 2 prompt | Cached | Written |
|---|---|---|---|
| No breakpoint | 37,022 | 11,116 | 25,780 |
| Breakpoint at the boundary | 37,023 | 32,933 | 3,964 |
| Breakpoint, one byte changed in the prefix | 37,024 | 11,116 | 25,782 |

Turn 1 of each arm read nothing and wrote ~36,900. Every uncached token was written, at 1.25x input.

### HuggingFace
- Requests use Hugging Face's OpenAI-compatible router (`https://router.huggingface.co/v1`); the serverless `api-inference.huggingface.co` API is retired (#2111)
- Tool support varies per routed provider and is unverified, so `supports_tool_calling()` always returns `False`, and a call carrying tools is refused with `CallShapeUnsupported` before any request

### Local Models (Ollama/vLLM)

Tool calling is a property of the **endpoint**, not of the model name (#1356):
the same weights do tools under vLLM `--enable-auto-tool-choice` and do not
under a llama.cpp build with no chat template, so there is nothing in a
self-hosted model id to infer capability from.

The protocol is chosen by the **path** of `LOCAL_LLM_URL`, by the single
predicate `resolve_local_transport` that `generate()` also dispatches on — the
capability answer and the request that gets sent cannot disagree. The hostname
is never consulted: `http://ollama:11434/v1` is Ollama's OpenAI-compatible
endpoint and is treated as one.

- **Ollama native `/api/chat`** (selected by an `/api`, `/api/chat` or
  `/api/generate` suffix; FaultMaven always posts to `/api/chat`, which carries
  the conversation): `supports_tool_calling()` is always `False`. The transport
  sends no `tools` and parses no `tool_calls`, so this is not model-dependent
  and an operator declaration cannot override it (#2016 declined native tool
  calling). The startup gate refuses to boot here unless
  `ALLOW_TOOLLESS_INVESTIGATION=true`.
- **OpenAI-compatible `/v1/chat/completions`** (a bare host, or a `/v1` or
  `/v1/chat/completions` suffix — the suffix is stripped before the request URL
  is built, so no form doubles the path): assumed capable, the same default
  `BaseLLMProvider` gives every other OpenAI-compatible provider. A stack built
  without tool support is declared with `LOCAL_LLM_TOOL_CALLING=false`, which is
  the local equivalent of the Fireworks denylist, keyed on the deployment rather
  than on a catalogue entry that does not exist here.
- Structured output is a separate axis and still keys on the model family:
  `functionary`/`hermes` report `FUNCTION_CALLING`, everything else
  `BEST_EFFORT`. That signal promotes above the safe default rather than
  refusing below it, and it is subordinate to `supports_tool_calling()`.

## Configuration

Provider and model selection is configured in `config/settings.py` under `LLMSettings`. The fallback chain determines which provider is primary and which are fallbacks (with `STRICT_PROVIDER_MODE=true`, the default, there are no fallbacks).

```env
# Provider selection — always set the model EXPLICITLY with the provider
CHAT_PROVIDER=fireworks
FIREWORKS_MODEL=accounts/fireworks/models/deepseek-v4-flash

# Per-role overrides (see Role Routing above)
# CLASSIFIER_PROVIDER=gemini
# GEMINI_CLASSIFIER_MODEL=gemini-3.5-flash-lite

# Timeout — global default; per-provider override below for slow models
LLM_REQUEST_TIMEOUT=90
LLM_PROVIDER_TIMEOUT_OVERRIDES='{"fireworks": 180}'
```

## Error Handling

LLM errors carry retryability information:
- **4xx errors** (client errors): Non-retryable, fail fast
- **5xx errors** (server errors): Retryable with backoff
- **Timeouts**: Retried once (`max_deadline_retries`, a deadline-shaped failure). Per-provider ceiling resolves via `LLM_PROVIDER_TIMEOUT_OVERRIDES.<provider>` first, falling back to `LLM_REQUEST_TIMEOUT`, and bounds each routed attempt on that provider. See [adding-llm-providers.md](../guides/adding-llm-providers.md) for the resolution rule.

See `LLMException` in `faultmaven/exceptions.py` for the retryability system.
