# Case-Scoped PII Redaction Architecture

## Context

FaultMaven is a SaaS product where user log data crosses a trust boundary: user uploads data (logs, configs, traces) which FaultMaven sends to external LLM providers for analysis. PII in this data (IPs, emails, hostnames, API keys) must not reach external APIs.

However, FaultMaven is a troubleshooting tool. The user needs to see real values in responses. Naive redaction that strips IPs also strips the data users are investigating.

This creates three requirements:

1. **LLM never sees raw PII** — all content sent to external providers must be redacted
2. **User always sees real values** — responses must contain original IPs, emails, etc.
3. **Cross-file consistency** — the same IP must get the same placeholder across all evidence files in a case, or the LLM cannot correlate across files

## Problems Solved

### 1. Cross-File Placeholder Collision

**Before:** `DataSanitizer._sanitize_text()` creates a fresh `entity_registry` on every `sanitize()` call. Two files with different IPs both get `<IP_ADDRESS_1>` — the LLM concludes they are the same entity.

**After:** A single `CaseRedactionContext` persists the registry across all `sanitize()` calls within a case. IP `10.0.0.1` always maps to `<IP_ADDRESS_1>`, IP `10.0.0.2` always maps to `<IP_ADDRESS_2>`, regardless of which file they appear in or which turn processes them.

### 2. Tool Results Bypass Redaction

**Before:** `search_file` and `deep_analysis` read raw unredacted file content and pass it directly to the LLM via the tool execution loop. Even if the prompt was redacted, the LLM saw raw PII through tool results.

**After:** Tool results are redacted with the same case-scoped registry before being appended to the LLM conversation. The registry ensures consistency — an IP that appeared in the prompt as `<IP_ADDRESS_1>` also appears as `<IP_ADDRESS_1>` in tool results.

### 3. No Reverse-Substitution

**Before:** The LLM responded with `<IP_ADDRESS_1>` placeholders. These were returned to the user as-is. Users saw placeholders instead of real values.

**After:** `InvestigationService.prepare_turn()` calls `redaction_ctx.reverse()` on the agent response before returning it to the user, in its `_absorb_engine_result` phase (`investigation_service/turn_results.py`). The user sees original values.

## Architecture

Redaction is a **case-scoped, LLM-boundary concern** managed by the MilestoneEngine (which has `case_id`), not the Router (which is a generic LLM abstraction).

```text
User uploads file
    → stored raw (never redacted at rest)
                                            ↓
InvestigationService.prepare_turn()
  ├─ Preprocessing (classify_and_extract) builds the file's summary and
  │  structural index from the raw content; both are persisted raw
  ├─ load_case_redaction(): the turn's ONE CaseRedactionContext, its registry
  │  loaded from Redis (#1956)
  └─ intent classifier / out-of-band triage and answer: sent through it
                                            ↓
MilestoneEngine._process_turn_impl()      (handed the same context)
  ├─ Context builder assembles the prompt from evidence, uploads, user message, history (raw)
  ├─ Redact the prompt with the case-scoped registry              (StructuredOutputGenerator)
  ├─ Send to LLM
  ├─ LLM calls tool → execute (a search of our own stores finds the address a
  │  placeholder stands for) → redact result with SAME registry → return to LLM
  │  (a tool that calls a model itself — case_evidence_search,
  │  deep_analysis — sends through the SAME context, via ToolContext)
  ├─ LLM responds with placeholders
  └─ Save registry to Redis                                       (_finalize_turn)
                                            ↓
InvestigationService.prepare_turn()
  ├─ Save the registry again if anything after the engine grew it (a save with
  │  nothing new writes nothing)
  ├─ turn_results._absorb_engine_result: reverse-substitute placeholders → original values
  │  (every route's reply: engine, terminal Q&A, out-of-band)
  └─ turn_response._build_turn_response: build the TurnResponse (real IPs, names, etc.)
                                            ↓
InvestigationService.commit_turn()
  └─ the turn's one commit (#1882), then the TurnResponse is returned
```

Redaction happens at one boundary: where content leaves for an LLM. Everything upstream (the upload, the summary and structural index preprocessing builds from it, the evidence) is stored and assembled raw. The engine redacts the assembled prompt and every tool result with the case-scoped registry, and every other model call made on the turn's behalf sends through the same context, so one consistent namespace covers all the PII that reaches the model, whichever file, turn or call it came from.

### Why MilestoneEngine, Not Router?

The Router is a generic LLM abstraction — it routes requests to providers, handles caching, manages fallback chains. It has no concept of cases or evidence files. Putting case-scoped logic in the Router would violate separation of concerns.

The MilestoneEngine owns the case lifecycle. It has `case_id`, manages the tool loop, and controls what content reaches the LLM. It is the natural owner of the redaction boundary.

The Router keeps its own `SANITIZE_PII` pass in `route()`, over the same injected sanitizer (#2235), as a safety net for other LLM calls. For investigation turns and the knowledge-authoring paths (below), the prompt is already redacted at the engine layer, and the Router's sanitizer sees only placeholders — which don't match any PII pattern, so they pass through unchanged.

## Components

### CaseRedactionContext

**File:** `infrastructure/security/case_redaction.py`

A bidirectional PII registry scoped to a single investigation case. Backed by Redis for cross-turn persistence.

```python
class CaseRedactionContext:
    _forward: Dict[str, Dict[str, str]]  # entity_type → {value → placeholder}
    _reverse: Dict[str, str]             # placeholder → original value

    async def load()       # Load registry from Redis
    async def save()       # Read the stored registry, merge missing entries in (HSETNX), refresh the TTL
    def sanitize(text)     # Redact PII using case-scoped registry
    def reverse(text)      # Replace placeholders with originals
    async def sought_in(text, query)  # Find in a stored text the addresses a query's placeholders hide
    def address_named(argument)       # The same for an exact lookup
    async def cleanup()    # Delete Redis key (case closed)
```

**Key behaviors:**

- `sanitize()` delegates PII detection to `DataSanitizer.sanitize_text_with_registry()` but passes the case-scoped `_forward` registry so the same value always gets the same placeholder
- `reverse()` is one pass over the text whatever the registry's size (#3116): each `<...>` token is looked up in the reverse map, a token that is not a key is left as it is, and a replaced value is not scanned again, so an original that holds another placeholder keeps it
- Redis key: `redaction:registry:{case_id}`, a HASH: field `json.dumps([entity_type, value])`, value the placeholder. TTL: configurable (default 7 days), refreshed on every save of a case that has entries — so an active case's registry lives the TTL past its last turn
- If Redis is unavailable: works in-memory (consistent within turn, not across turns)
- If `enabled=False`: every method returns its input unchanged (zero overhead)
- `save()` MERGES (#1956). It reads the stored registry into the context, then writes each entry the context holds that is not stored with `HSETNX`, and refreshes the TTL with `EXPIRE`, the writes and the `EXPIRE` in one MULTI/EXEC transaction (a dropped connection cannot leave a registry with no TTL). The stored registry only grows, and an entry already there is never replaced, so contexts on one case key — two concurrent turns, a turn and the case title, a context whose `load()` failed — never drop each other's entries, in any save order, with no lock and no retry: Redis writes each field atomically. Reading first also restores entries the key lost when it expired under a live context. A save with nothing new writes no field but still refreshes the TTL. It used to write the context's whole registry as one JSON value, so the later of two saves erased the other's new entries.

Built through one loader, `load_case_redaction(case_id, sanitizer, redis_client)` (enabled by `should_redact()`, TTL from `redaction_registry_ttl_hours`); the send sites use two helpers, `case_redacted(text, ctx)` and `case_redacted_messages(messages, ctx)`, which pass through when there is no context.

### DataSanitizer.sanitize_text_with_registry()

**File:** `infrastructure/security/redaction.py`

A new method on `DataSanitizer` identical to `_sanitize_text()` but accepting an external `entity_registry` instead of creating a fresh one. This is the integration point between case-scoped redaction and the existing detection pipeline (the secret finder + Presidio NLP).

The existing `sanitize()` and `_sanitize_text()` methods are unchanged.

### DataSanitizer Detection Pipeline

The sanitizer has two detection stages, both configurable through `ProtectionSettings`:

**Stage 1 — Secrets, in-process** (`DataSanitizer.redact_secrets`): the single-pass finder, `infrastructure/security/secrets/`, read through `secrets/reading.py`. It reads a text once and names each secret's span and type, and private IP and MAC addresses. The document preparation worker reads with the same finder, addresses left as text (`network=False`). Each span becomes its placeholder; a keyed secret's span is its value, so the key stays in clear.

*Limits.* A text can be too costly to read, so a reading has limits, and what it did not read is **withheld, never sent**:

| Limit | Where | What happens |
| --- | --- | --- |
| Steps (`engine.CAP`) | a call | The records after it each become one `<WITHHELD_digest>`, kept out of the registry; the text goes on |
| 30 s of the thread's own time (`DEADLINE_SECONDS`) | a call | `RedactionLimitReached`: no part of the text comes back |
| 60 s by the wall (`TURN_SECONDS`) | a turn's calls together (`turn_allowance`, opened by `InvestigationService`) | the same |

`RedactionLimitReached` is a `RedactionUnavailableError`, so no caller falls back to the text it holds (`test_redaction_limit_callers.py` holds each to it). A turn, or a document conversion, answers **422 `REDACTION_LIMIT`** and says to send less; the analyzer is not involved, and a retry of the same text meets the limit again. A tool result is withheld alone, and the model is told so; so is one that waited 10 s (`TOOL_RESULT_WAIT_SECONDS`) for other long texts to be read (`RedactionBusyError`). A document the preparation cannot read whole is refused (`DOCUMENT_TOO_COMPLEX`). `faultmaven_redaction_limits_total{consumer,limit}` counts each, and the waits that ran out (`busy`), and `GET /admin/config/status` reports `features.redaction_within_limits`.

*A caller that keeps only the start of a text.* What names a secret can come after it (a Kubernetes Secret's `kind` follows its `data`), so such a caller reads the text's first 1,900,000 characters (`WINDOW_CHARS`) and, of a longer text, keeps no more than its first 143,232: 1,756,768 (`MARGIN_CHARS`) before the window's end, which is the largest Secret Kubernetes stores (1 MiB of `data`, 1.4 million characters of base64) with its annotations. Title sources do, and so does the tool loop, which cuts most results only after redacting them. The trim of a `kb_qa` answer, the excerpt a tool itself returns and the prompt's own cuts do not: see the named limits. Named limit: a structure over 1,756,768 characters that begins in those.

*Threads.* Every `async` caller redacts on the sanitizer's own threads (`in_redaction_pool`). A text over 20,000 characters is read only while it holds a slot, one for texts up to 200,000 characters and one for longer ones, and the shortest that waits is next, so slow texts sent over and over hold up an ordinary one by a single reading; and a call that may read one runs on threads of its own, so no short text waits behind it. The wait is its turn's time and ends with what the turn has left (30 s outside a turn). A text not read for the wait is withheld as a `RedactionUnavailableError`, as when the analyzer is down: it is not the text's fault, and it can be sent again. A task a turn starts is held to the turn's time until the turn ends. One reading redacts nothing and takes none of the turn's time: the one that decides whether a long paste may show its end ([Evidence Context Assembly §3](../investigation-engine/evidence-context-assembly.md)). It has a slot of its own, waits for it at most 0.25 s and goes without an answer after that, and a fixed count of steps a turn bounds it.

*Dictionary keys.* A string or number under a key that names a secret is judged by the finder's own rule for a key and its value: a secret becomes `[TYPE_REDACTED]`, which enters no registry, and anything else is sanitized as text or comes back as it was, with its type. A list is judged by element. `true`, `false` and `null` are no secret. A key that says only `key` (`session_key`, `deploy_key`) hides a value that reads as a random token (`[KEY_REDACTED]`, or `[API_KEY_REDACTED]` after a word vendors use for a credential), or for `unseal`, `recovery` and `deploy` a code in groups (`RPXO-1882-XR2P-99AB`), and nothing else. A lower-case path under a bare `secret` (`secret=billing/db`) names a store's entry and stays in clear (named limit). A `{"name": "DB_PASSWORD", "value": …}` pair is not joined (named limit).

*Named limits of the finder.* `password=hunter2 10.0.0.5` hides both as one span, since an unquoted value may run to its line's end, and so does a sentence after `password=x`. `curl -u admin:10.0.0.5` hides nothing in a document. A database URL's user stays in clear. A key more than five words from its value (`the admin password for your new Argo CD install is: …`) hides a value in quotes, one with a digit, or one with capitals or signs inside it; a bare word stays, and so do letters alone that a sentence goes on after under a token's key. `secret_id: admin-pass-12` reads as an entry's name.

- On a command line a value runs to its word's end, an operator glued inside it included (`-pTr0ub4dor&3`, since `ps` and a log print a quoted password bare), and the command named after the operator is read too. A `name=` after the operator is a pair of its own and stays in clear.
- In a URL's query a value ends at `#`; in a form's body it does not, though what is written as a tag (`<b>`) ends it there too.
- A key glued after another value by a comma, a quote or a bracket ends that value only when it reads as a key's name (`a=x,password=y`); one short key alone after a password (`password=ab,c=d`) is read as part of it.
- YAML's explicit key (`? password`), a lone `\r` as a line end, a `-Dname=value` flag's unquoted tail and `Bearer $uperS3cret` (a variable, by its form) are not read.
- **Sentences.** `the password is X`, `password was changed to X`, `pw: X` and their Spanish, Portuguese, French, German and Dutch forms hide X when it is quoted or is composed as a password is (letters with digits or signs, not a method, a version, a date or a host). A password of letters only, a spaced passphrase and `user / password` with no such word stay in clear.
- A command substitution or a template is a reference, whatever it holds (`password: "$(echo x9)"`).
- Sealed text (sops, Ansible Vault, `{cipher}`, sealed secrets) is made to be stored in the open and stays in clear. jasypt's `ENC(…)` is hidden: its default until jasypt-spring-boot 3.0.0 is a 56-bit DES key made with 1,000 rounds of MD5, and the text does not say which algorithm wrote it.
- A client name glued to an address that is glued to another needs a second reading (`…:5510.0.0.5mysql -px`): titles are read until nothing changes, other text once.
- Reading a redacted text again may hide more: a client's name inside a hidden value no longer says that the line is a command. It never shows more.
- A `-p` holds a password only where a client is named with it (`mysql -pX`). `-pX` alone stays in clear, a port as often as not, and so does one whose client is named in another field of the same log line (`{"binary":"mysql","argv":"-uroot -pX"}`).
- A pair split across two JSON log records (`- name: DB_PASSWORD` in one, `value: X` in the next) is not joined.
- Text that parses as no format (quotes that do not pair, a list cut short) is read as lines, as far as they allow.
- Under a key that names a secret, a YAML alias (`password: *pw`) is hidden though it holds no value, and an anchor (`password: &pw X`) stays in clear while its value is hidden.
- A client's name written in `\u` escapes inside a string nested two levels deep is not recognised, so its `-p` value stays in clear.
- MariaDB's `IDENTIFIED VIA … USING PASSWORD('X')` is not read; `IDENTIFIED BY 'X'` and `PASSWORD 'X'` are.
- A token shorter than its provider's shape is not read as one, nor is a secret glued after it (`sk-ant-api03-xxxx@X`).
- A value is missed when it is read apart from what shows it to be secret. A Kubernetes Secret's values under keys that do not name a secret themselves (`.dockerconfigjson`, `DATABASE_URL`, `config.yaml`) are known by `kind: Secret`. In base64, under `data`, they stay in clear when a cut or a tool's excerpt leaves that line out, and when a line directly above the manifest breaks its parse (the tag and the `[Source: …]` line that the prompt writes above an item, `- a note`, `[INFO] key: v`). So does the first part of a value known only by its whole form, when a cut splits it (`postgres://app:Wint3r-2`, a provider's token), and the end of a private key whose `BEGIN` line was cut away. A value under a key that names a secret (`password: …`) is hidden as long as its key is read with it. The prompt cuts long items, messages and older replies. Listed in #3489.
- Other spellings known to be unread and not accepted as limits (tool flags, directives, variables, list forms, escaped markup) are listed in #3489.

**Stage 2 — Presidio NLP** (`_apply_presidio()`): Sends text to Presidio Analyzer/Anonymizer services for NLP-based entity detection. Two settings control behavior:

- `entities_to_protect` — which entity types Presidio detects. Default excludes `PERSON`, `DATE_TIME`, `NRP`, `LOCATION`, and `URL` because spaCy NER (trained on prose) produces false positives on machine-generated log data (month abbreviations, hostnames, and syslog fields misclassified as person names).
- `min_score_threshold` — minimum confidence for Presidio detections (default: 0.85). Higher thresholds reduce false positives at the cost of missing some true PII.

Both values are read from `ProtectionSettings` in the constructor. The constructor always resolves settings via `get_settings()` if none are injected.

*JSON.* A tool's result is redacted as JSON, where a tab is a backslash and a `t`. To the analyzer that `t` is a letter of the word after it, so it would miss a card number there. The analyzer is therefore sent a copy of the same length (`_for_analyzer`), in which line breaks stand for the escapes of JSON text, and its offsets are applied to the text itself. JSON text is what follows `{"` up to the end of its line. An escape that writes a letter or a digit stays, and so does one of a quote, a slash or a backslash. Text outside JSON is sent as it is, and the secret finder's input is not changed.

*Named limits of the analyzer's reading.*

- JSON inside a JSON string, where an escape is written twice, is read as it is written: a card number after such an escape stays in clear. So does one after an escape in JSON with no `{"` before it on its line (a list of strings, JSON over several lines).
- In plain text that follows `{"` on a line, a backslash and one of `b`, `f`, `n`, `r`, `t` read as an escape, so that letter stays in clear before a mail address (`CORP\rita@…`).
- A mail address directly after `key=`, a path or a quote can be read with those characters, and its placeholder then stands for both.
- A name with an accented letter has one placeholder in a prompt and another in a tool's result, where JSON writes that letter as an escape.

### The Secret Finder

**Files:** `infrastructure/security/secrets/`

One finder reads secrets for every consumer: the sanitizer, case titles, the document preparation worker, uploads kept in place of an extract, the config extractor, the runbook gate, and the log renderer (its header names). Its rules are stated once, in the docstring of the module that holds each:

| Module | States |
| --- | --- |
| `engine.py` | The pass: which reader owns which characters, the cap and the deadline, what a limit leaves unread |
| `keys.py` | Whether a key names a secret, and of what type: one vocabulary, one procedure |
| `values.py`, `code.py` | Whether what follows a key is a credential, or a reference, a placeholder, a setting or program code |
| `shapes.py`, `network.py` | What reads as a secret by itself (provider tokens, private keys, URLs with credentials), and private addresses |
| `lines.py`, `forms.py` | Pairs on a line, headers, a value on the next line, SQL and XML; sentences and directives |
| `commands.py`, `structure.py` | Command lines; YAML and JSON with their nested strings |
| `marks.py` | What a pass writes: a written mark is an atom no reader reads, so a second pass changes nothing the first settled |
| `reading.py` | How a consumer reads: the limits, the window, the splice |

What holds the rules is the acceptance set, `tests/eval/redaction_acceptance/` (its `README.md` states the tiers, the floors and the commands): a labelled row for each claim of a redactor issue or review, properties over all of them, and hostile shapes whose cost must grow with their length alone. A rule changes with its row; a row tagged `limit` is a value the finder is known to miss, or to hide without need.

**What it does not promise.** The finder is a set of rules, and a credential written in a way no rule reads is sent. How often is measured on texts written for it by authors who had not seen the rules, and recorded with the change that last moved it (the pull request of each finder change).

**When a new gap is found.** The design stands, and a gap is filled inside it:

1. Look for it first in the named limits above and in #3489, the one list of known misses. Findings with one cause are one entry.
2. For text sent to a model, check that `SANITIZE_PII` was on: while it is off, the send itself redacts nothing, by design. Titles, documents and stored configs are read for secrets either way. Then run the text alone through the finder. If a value stays in clear, a rule is missing. If it is hidden, the rule is right and what was sent is not that text: it was cut, excerpted, or joined to a line that breaks its parse.
3. Fix it when real use shows it: a user's report, or real stored text. Until then it is an entry in #3489 and nothing is built (decided 2026-12-26). A real report is a leak: the credential is changed first, and the reported text never enters this repository, which is public.
4. A missing rule goes in the one module that states its kind, with a labelled row (a made-up value of the same shape) in the acceptance set, inside the cost bounds. A line our code adds around a text is written so that it does not change how the text is read.
5. A change to where redaction happens, or how often, is a change of this design, and is decided before it is built. Reading an item for secrets before the prompt is assembled is one, whatever is done with the result. One such reading is decided (2026-12-29, #3595): it chooses whether a long paste shows its end, and hides nothing.

Tried and dropped, not to be started again without new evidence:

- *Reading a text again until nothing changes.* The grammar before this finder did, and each fix opened new gaps. One reading replaced it (#3530).
- *A model beside the finder,* below.
- *A redacted copy of the case, made before the prompt is assembled* (#3602, December 2026). It hid a manifest's values in every prompt, for about 230 lines and a second place where redaction happens. Without it, none of the 1,087 pieces the finder hides in 2,352 stored files came out in clear; in 16 of 75 stored messages some did, all words of the assistant's own sentences. That is simulator data, so a real credential that does is new evidence.

**Why no model is added.** OpenAI's Privacy Filter, an open model that labels private details and runs offline, was tested beside the finder in December 2026 and not adopted. Its marks were joined to the finder's on 193 documents written for the test, counted once against marks set beforehand:

| Documents | Finder | Finder and model | Mark |
| --- | --- | --- | --- |
| The finder's misses it hides | – | 17 of 45 (37.8%) | at least 40% |
| Clean ones marked | 9 of 98 (9.2%) | 14 of 98 (14.3%) | at most 5 points more |
| Every secret hidden | 50 of 95 (52.6%) | 67 of 95 (70.5%) | target 80% |
| A value the reader needs hidden | 1 of 193 (0.5%) | 16 of 193 (8.3%) | at most 5% |

- It missed each of the first two marks by one document. The last row weighs most: a hidden value can be the one that explains the incident.
- For chat it was too slow to count: 0.5 to 0.6 s for a 525-character message on 2 CPUs, against a limit of 0.3 s. A 64 KB document took about 36 s.
- It needs 6 to 9 GB of memory at its peak, so a pod of its own, and those times need a rewrite of its published runtime that would be ours to maintain.
- Reconsider when real use shows secrets passing in documents, or when a better or faster model exists. Training this one on such documents was not tried. A hosted model is no candidate: the text would leave before it is redacted.

**The config extractor** reads the file as written with the finder and puts a stand-in of its own in each secret's place before any parser sees the text, so what is parsed, counted and printed holds no secret, whatever a parser makes of it (an alias printed again, a merge, a nested string). A stand-in is a number where the secret reads as a bare value and a word elsewhere, so the file parses as it did, and prints as `[REDACTED]`. Named limits: a secret under a tag its stand-in does not fit (`password: !!binary …`) leaves the file unparsed, and an item of a list, or a `value:`, under a key that names a secret shows when nothing else says it is one. A long random value under a key that names no secret prints too, unless it has a provider's shape; so does a literal inside a reference (`$(echo …)`, `${{ secrets.X || '…' }}`), and now and then the tail of an unquoted password that holds separators of its own (`[`, `;`, `,`). A file no parser reads is then stored as an [upload kept in place of its extract](../data-processing/data-preprocessing-design-specification.md) is.

### One Context Per Turn

**File:** `modules/agent/domain/services/investigation_service/service.py`

`InvestigationService.prepare_turn()` loads the turn's context once, through `load_case_redaction()`, and hands the SAME instance to every model call it makes on the turn's behalf (#1956): the intent classifier (`IntentResolver.resolve`), the out-of-band triage and answer, and `MilestoneEngine.process_turn(redaction_ctx=...)`, which passes it to the turn's generation, the terminal Q&A path and the `ToolContext` its tools run with. One load, one registry, one reverse. Two contexts on one case key would each hold a snapshot, and whichever saved last would drop the other's new entries. A direct engine call (no context handed in) loads the case's own through the same loader.

### Model Calls on a Turn's Behalf

Every send site redacts what it sends through the turn's context, at the send: `messages = await case_redacted_messages(..., redaction_ctx)`, then `route_model_call(router, messages=messages)`. The helpers (`infrastructure/security/model_content.py`, #1998) require the context and return minted values (`ModelText`), which the model boundary checks at runtime; there is no `None` pass-through. `route_model_call` (`infrastructure/llm/dispatch.py`, #1998 P2) is the one way production code reaches a router: it runs the boundary's content check before any router, a test's double included, and REFUSES a raw send at the line that made it, before any network I/O (`RawModelContentRefused`, #1998 P3; there is no warn path), as it refuses a keyword `route()` does not declare (`system=` would pass a test's double and fail the real router with a bare `TypeError`). The seam and the dispatch are imported under their own names and only ever called, and only `router.py` reads a registry's `route_request` (rules A3 and S2 of the dispatch lexical test), so the census below sees every send. A lexical rule (S in `tests/unit/architecture/test_model_dispatch_lexical_1998.py`) flags `.route` read anywhere else, with no file exempt: the knowledge-authoring sites moved onto the seam in #1998 P2b. A refusal is a programming error and never a reason to fall back: every handler between a send site and its request or job boundary re-raises it, and `tests/unit/architecture/test_model_refusal_propagates_1998.py` is the guard — a lexical census of every function that names the seam or the dispatch, each driven from its boundary (the turn, a route, a detached job) with the real seam refusing its sends, plus a rule that a send-site function's own broad handlers sit behind `except RawModelContentRefused: raise`. The turn route's post-commit auto-title is side work with its own boundary: the turn has committed, so a refusal there is recorded at ERROR under its class, no fallback title is written, and the turn's response stands (a 500 would answer for a committed turn, and an unkeyed retry would run it twice). A route answers a refusal as a 500 `SERVICE_ERROR`, never as the AI provider's failure. In the test suite a raw send raises at the send; a test that sends unminted content on purpose asserts the refusal (`tests/model_content.py`'s `refusal_pattern`).

In the engine's tool loop every message is minted: the base prompt by `case_redacted` once, at the top of `_generate_structured_output_inner`; each tool result by `case_redacted` before it is cut to the cap (the cut keeps it minted: `text_budget.fixed_text_like` mints the markers it joins, from a closed set it checks — the end markers, the code fences, the elision notice with only its count — and raises on anything else); the model's own reply, echoed back, by `model_output`, in the OpenAI chat shape whatever the server answered in; and the fixed text — the DA system instruction, the recovery nudge, the elision marker, the schema instruction — by `non_case_text`, each site declared in `tests/unit/architecture/test_non_case_text_census_1998.py`.

| Call | Carries | Reversed |
| --- | --- | --- |
| `case_evidence_search` synthesis (`DocumentQATool.answer_question`) | case evidence chunks (stored raw) | in the engine's final reply, from the registry the call filled |
| `deep_analysis` (`LocalTier2Service.analyze`) | raw file sections | same |
| Intent classifier (`IntentResolver._classify`) | the user's typed message | nothing to reverse (a digit) |
| Out-of-band triage and answer (`out_of_band.py`) | the user's message and the last answer | the answer, by the service with the turn's context |
| Case title (`title_generation._generate_title_with_llm`) | the case's user text | **never** (below) |

These all reach the model through the router (`llm_provider`); none goes to the dedicated `DA_PROVIDER`. What skipping the case pass costs is the registry, not the text: the router's own pass under `SANITIZE_PII` produces the same text, but a value it alone redacts never enters the case registry, so its placeholder in an answer cannot be reversed for the user — and protection would rest on whichever router `LLM_ROUTER_CLASS` configures.

**Titles are never reversed.** A title is shown to every reader of the case, in every list, so a real value restored into it would be a disclosure. The title builds its own context through the loader, after the turn's save (it runs once the turn has committed), and sends its prompt through it; `is_title_valid` refuses a title carrying a placeholder anywhere, in any letter case, which sends it to the extractive fallback.

**No title carries what the sanitizer detects (#1967).** This holds on every title path (smart-extractive, LLM, fallback) and whatever `SANITIZE_PII` says. Two steps in `modules/case/api/title_generation.py` enforce it:

- **Sources.** Every title source (problem statement, evidence and file summaries, chat, description, the regenerate route's `hint`) passes `_scrub_title_source` first. That runs the sanitizer's in-process secrets half on the raw text, off the event loop. The raw text comes first because a credential is detectable only whole: when `_sanitize_title_content` ran first, its email and path patterns cut credentials into fragments that nothing then matched. Each placeholder then becomes a type marker (`[password]`), and `_sanitize_title_content` runs last.
- **Candidates.** Every candidate then passes `_passes_disclosure_gate`, the sanitizer's full detection, with Presidio when the analyzer answers. This happens where a candidate is validated, so the fallback still runs, and once more right before the write. One generation shares a verdict memo, so each distinct candidate costs one detection.

A deployment whose posture is fail-open (`SANITIZE_PII=false` or `PROTECTION_FAIL_OPEN=true`) accepts secrets-only detection while the analyzer errors, as every other redaction path does. Otherwise the gate fails closed. If the sanitizer is missing, raises, or answers with something that is not text, no title is written, and `POST /cases/{id}/title` answers 503.

### Tool Arguments

The model holds only placeholders, so its tool calls carry them, and the stored files hold the values. Three tools, which read this deployment's own stores, find the address behind an IP, MAC or mail placeholder of the case (#3710). Every other tool is given the placeholder, `web_search` above all: its query leaves the deployment.

- **`search_file` and `deep_analysis`** match lines in a copy of the file (`sought_in()`): each address the query names becomes a marker, one letter of Linear A three times, in its place in the query too. To a pattern it is a word, as the address is (`\b`). An IP or MAC address counts where the redactor's own shape (`secrets/network.py`) fits exactly it, and a mail address where it is not part of a longer one, in any letter case and with either MAC separator; two placeholders of one address are one marker. So `10.0.0.5` is not found in `110.0.0.5`. An IP address outside that shape (a public one, where the analyzer is set to hide it) is not searched for, and the result carries the note. A line counts by the address it holds, also where the redactor reads that text as something else (`password=ann@shop.example`, shown as a password).
- **Keywords** keep what they hold beside the address (`SRC=<IP_ADDRESS_…>`, `<IP_ADDRESS_…>:443`) and lose only the punctuation around them. They come before the query's other words, since `deep_analysis` reads a limited number.
- **The copy only says which lines match.** Every text of a result, and the sections sent to `deep_analysis`'s own model, are the file's, redacted as in any prompt: what stands in an address's place can keep the redactor from reading a secret beside it (`10.0.0.5 password: …`). The markers that a result would show (`matched_keywords`, an invalid pattern's error) are turned back into placeholders (`search_file_worker.write_texts`).
- **`find_entity`** looks up the address when its whole argument is the placeholder (`address_named()`), and its result names the argument as it was sent.
- **The result's note** (`hidden_value_note`; `note` for `find_entity`) is there when the query holds more than the placeholders searched for: another placeholder (a secret's, which no search is ever made for, or one this case did not register), a part of one, or most patterns over some. It keeps an empty search from reading as "the file does not hold it". It is one fixed sentence, true of every search: what is searched for (an address named by its whole placeholder, exactly as shown), that no other hidden value is, and that such a value is found by the words around it. So it names nothing of the query, and the pattern that decides on it (`_LIKE_ONE_RE`) may give it once too often. A second sentence says when the file writes the address in a way the query does not name, since such a line shows another placeholder.

### MilestoneEngine Integration

**Files:** `core/investigation/milestone_engine/turn_generation.py` (the main turn path) and
`core/investigation/milestone_engine/terminal_turns.py` (`TerminalTurnHandler`,
the terminal Q&A path) — both are handed the turn's context and build none of
their own. The `StructuredOutputGenerator` collaborator (`generation.py`)
redacts the prompt and tool results within the shape it owns, through
`case_redacted`.

The engine manages the redaction lifecycle across `_process_turn_impl()` and its
phases:

1. **Receive context** — from the service (or, on a direct engine call, loaded through `load_case_redaction()`), passed to `_generate_turn_response` (`turn_generation.py`) and the terminal Q&A path
2. **Redact prompt** — at the entry to `StructuredOutputGenerator.generate_structured_output()`, covering both DA (tool-augmented) and single-shot paths
3. **Redact tool results** — in `StructuredOutputGenerator._tool_augmented_generate()` after `_format_tool_result()` and before truncation/append
4. **Save registry** — after LLM call completes, before returning result, in `_finalize_turn` (`turn_completion.py`). It is not part of the turn's commit and need not be: a pseudonym is a keyed function of the value, so mappings left by a turn that then fails are a harmless superset (#1882)
5. **Return context** — threaded through `_finalize_turn` as a phase input/output, then included in the result dict

`should_redact()` is the one copy of the decision: a sanitizer is configured (the DI container hands one out) AND `SANITIZE_PII` is on. When it is `False`, `CaseRedactionContext` is created with `enabled=False` and all operations are no-ops. Every path that sends case or document text to a model reads it — `test_every_redaction_context_is_enabled_by_should_redact` fails on a context built any other way; the only constructions are `load_case_redaction()` and `model_boundary_redaction()`.

### InvestigationService Integration

**File:** `modules/agent/domain/services/investigation_service/turn_results.py`

The service sets the turn's context on every route's result, so the one reverse below covers the engine's reply, the terminal Q&A answer and the out-of-band answer alike. **Response reverse-substitution** happens in `prepare_turn`'s `_absorb_engine_result` phase (`modules/agent/domain/services/investigation_service/turn_results.py`), before the assistant row is appended:

```python
redaction_ctx = result.get("redaction_ctx")
if redaction_ctx:
    agent_response_text = redaction_ctx.reverse(agent_response_text)
```

### Knowledge-Authoring Paths

**Files:** `modules/knowledge/domain/services/conversion_service/` and `document_preprocessor.py` (case→runbook and document→runbook conversion)

The paths that turn a case or an uploaded document into a runbook send that text to a model too, and apply the same rule at the same layer (#1661, #1901). Each mints what it sends with `model_boundary_redacted(messages, sanitizer)` (`infrastructure/security/model_content.py`, #1998) and sends it through `route_model_call`. The context behind it is `model_boundary_redaction(sanitizer)` in `infrastructure/security/case_redaction.py`: the same class, over the same injected sanitizer instance the engine holds, enabled by `should_redact()`. It takes no case or conversion id: the context keeps no registry, so an id would key nothing, and placeholders are a keyed function of the value (#971), so they match the investigation's without one.

Every model call is covered: conversion's triage, analysis and per-failure-mode generation. Each redacts its whole outbound message list before the truncation retry, so a retry resends the redacted text, and outside any catch-all, so a `RedactionUnavailableError` stops the run with nothing sent — triage's fail-open guard and conversion's per-failure-mode error handling do not absorb it. A multi-mode conversion redacts every failure mode's request before it sends any (`ConversionService._prepare_conversion`), so a refusal on the third of six modes sends no generation and writes no draft, rather than leaving the first two behind. Only text content is redacted: `model_boundary_redacted` refuses a message whose content is not a string, or that carries a key other than `role` and `content` (`TypeError`), under every posture, instead of sending it unredacted.

It matters independently of the router. `LLMRouter.route()` runs a pass of its own under the same flag, with the same injected sanitizer instance (#2235), so a default deployment with `SANITIZE_PII=true` already sent this text redacted — but that pass is a property of the default router, which `LLM_ROUTER_CLASS` can substitute.

No registry is loaded or saved, and nothing is reversed. The investigation path reverses placeholders in the reply it shows the user; a runbook is de-identified knowledge, so the placeholders the model writes are what is persisted — the same text the default router's own pass produced before this layer existed.

### Knowledge Item Titles

**Files:** `modules/knowledge/domain/item_title.py`, `knowledge_service.py` (`ingest_runbook`, `upload_document`, `update_document_metadata`), `conversion_service/` (`service.py`, `job_persistence.py`, `runbook_scan.py`)

The rule: **no text derived from a runbook title reaches any reader, log or transcript unscrubbed, on any create, convert, verify or update path** (#1981). A title is shown to every reader of the tier it lives in (team and global included) and is never reversed. So it is redacted with the DI sanitizer **once, where it enters as raw text**, the scrubbed value is assigned back to the object it came in on, and everything else is derived from that value: the draft's id slug, its file name, the text of a runbook made from a template, the stored analysis, the API response, the log line and the case-transcript notice. Scrubbing a derived copy does nothing: a slug of `password=hunter2` is `...-password-hunter2`, which has no `=` left for a pattern to match. One helper, `sanitize_item_title`, is called at each point of entry:

- `ingest_runbook`, the one place a `knowledge_items` row is created (uploads, published drafts and the KB pack all reach it), and `upload_document`, which scrubs first because it writes the upload and draft rows from its own copy of the title, not the one `ingest_runbook` scrubs;
- `update_document_metadata`;
- `ConversionService`: a failure mode's title as soon as the model has written it (`convert_document`), a case's title as it arrives (`convert_from_case`), the title the model writes into a case draft's frontmatter (rewritten before the id is minted from it), the title typed into `create_runbook_from_template`, and `verify_draft`. `_persist_job_rows`, the one place a `conversion_drafts` row is written, redacts and cuts the title to the column and assigns the stored value back to the draft it returns, so the object and the row are one text. It is the backstop for the paths above and the entry for the disk scan, which derives nothing from a file's title first.

A draft is not author-only. `GET /knowledge/drafts` lists every global-scope draft to every user, and a case's drafts are listed to its readers (`GET /cases/{id}/reports`), so a draft's title is disclosed as soon as its row exists, well before it is published.

The helper runs the sanitizer to a fixed point (at most six passes), so every copy of a title is one text whatever the sanitizer's own idempotence. The secret finder settles in one call, but for an address glued to an address glued to a client name (`00:1A:2B:3C:4D:5510.0.0.5mysql -phunter2`), whose password the second call reads. A sanitizer that has not settled, that raises (`RedactionUnavailableError` under a fail-closed posture, `PseudonymKeyUnavailableError` in a cloud deployment with no key), that answers with something that is not text, or that is not wired, makes the helper raise `ItemTitleScrubUnavailable`. Every caller runs it before its first write, so nothing is left behind, and the API answers **503** with a generic detail (upload, update, convert, manual create, verify and scan), as `POST /cases/{id}/title` does for the case title gate (#1967). `POST /knowledge/scan` can answer it mid-walk: the files imported before the failing one stay imported. The conversion entry points refuse a deployment with no sanitizer before spending a model call.

A title longer than the item's column is refused with 422 where a user sends one (upload, update). The column cut comes **after** the scrub, and the cut text is scrubbed again until the two agree. A secret that straddles the column's length would otherwise be cut into a fragment no pattern matches. The item's title is cut to its `String(512)` at entry, so a title the item cannot hold never fails after the draft, job and upload rows are committed; the draft title and the stored upload file name are cut to their `String(255)`.

The KB pack is the one exemption: `kb_init` passes `shipped=True`, and `ingest_runbook` stores that title as written. A pack title is vendored, reviewed source, not user or model text. A redaction outage that begins after a healthy start (Presidio answering, then failing under a fail-closed posture) would otherwise raise out of the scrub and stop the platform corpus from seeding; a seed that starts with the analyzer already down finds secrets only and does not raise either way. The default is the scrub, and a test pins that no other call site passes `shipped`.

**A runbook body is never rewritten by redaction, on create or on update (#2012).** A title is a label; a body is procedure text, and redacting it cut commands: the sanitizer `update_document_metadata` used to run on an edit rewrote 20 of the 91 shipped bodies (`aws ecr get-login-password --region "$REGION"` became `get-login-password <PASSWORD_…> "$REGION"`, and every internal address became `<IP_ADDRESS_…>`). Instead, a body holding a live credential is **refused** with 422, before any row or vector is written: `enforce_runbook_security` (`runbook_validator.py`) refuses exactly what `find_security_hazards` reports as errors, at `ingest_runbook` for every non-shipped publish (upload, `verify_draft` of a template, conversion or case draft, including one whose `validation_passed` predates the check) and at `update_document_metadata` for every new body; `verify_draft` also checks the draft's own text first, so the lines named are the author's. Line endings are still normalised.

The credentials are what the secret finder reads in the body, in one call with a time limit of its own (`_READ_SECONDS`, 2 s of the thread's time); a body it cannot read in that is refused. The gate then judges each one: a credential is an error, and a placeholder, a reference or a known example is a warning that blocks nothing.

- **A provider's token, a key, a JWT, a bearer or basic credential** is judged by its secret part. Of a token that is what follows its prefix (`ghp_XXXX…` warns, `sk-ant-api03-xxxx` too), with what is glued to it (`ghp_xxxx$uperS3cret` is refused), and a password glued after it by `:`, `@` or an escaped `$` is a credential when it holds a digit and letters of both cases (`ghp_xxxx:Pr0dPassw0rd`, #3293). A private key is a credential when its base64 runs sum to 40 characters, and a JWT when none of its three parts is a placeholder.
- **A URL** is judged by its password, or by its user where that is a provider's token or the password is GitHub's literal `x-oauth-basic` (#3292). A URL whose whole userinfo is a masking regex (`sed -E 's|https://[^:]+:[^@]+@|https://***@|'`, #3240) warns. Each URL is read once.
- **A value its key makes a secret** (`password: x`, `--token x`, `the password is x`) is a credential when it holds a digit or reads as machine-made, names no file, variable or Secret (`master2.key`, `CF_API_TOKEN_2`, `basic-auth-2`) and is no known example (`password123`, `P@ssw0rd1234!`, `changeme`, a run of one character). **Named limit:** an unquoted password of letters only, and an unquoted passphrase, warn: on the 91 shipped runbooks every such value is an error message or a command's word. Of a value of several words the first is judged: before the next setting of a list (`password=x,DB=y`) by the same rule, before a sentence or a flag only when it has 8 or more characters, a digit and letters of both cases, so a lower-case password there is a warning.
- **A quoted assignment** to a name that ends in `password`, `api_key`, `secret` or `token` (`DB_PASSWORD = "…"`) is judged whole, and letters alone are a credential. So is a reference that can print a literal: a backtick, a `$(…)` with a printing command (#3015), a `{{…}}` template that renders a quoted text (#3362).
- **A placeholder** is strict: `<password>`, `${DB_PASS}`, `{{ x }}`, `[REDACTED:…]`, `$UPPER_NAME`, `YOUR_TOKEN_HERE`, and the `your-`, `example` and `placeholder` words with no digit. `$uperS3cret` and `example-Pr0d-pass` are secrets.

The refusal names each credential's type and lines, never its text, and says to use a placeholder and rotate the credential. The KB pack is exempt (`shipped=True`, `bootstrap/kb_init.py` only), and none of its 91 bodies holds an error; `test_runbook_gate_on_the_finder.py` records what the gate says of each. Drafts are validated by the same `find_security_hazards`, so a draft holding a credential fails validation and cannot be verified.

## Configuration

- `SANITIZE_PII=true/false` (default: `false`) — whether the redaction before LLM calls described here is on
- `PROTECTION_ENABLED=true/false` (default: `false`) — does not turn that redaction on; it makes Presidio read [some other texts](../../operations/security/pii-sanitization-configuration.md#while-sanitize_pii-is-off)

When both are `false`, Presidio is not used and its health checks are skipped at startup.

Additional settings for detection tuning:

- `REDACTION_REGISTRY_TTL_HOURS` — Redis key TTL for case-scoped registry (default: 168 hours / 7 days)
- `MIN_SCORE_THRESHOLD` — Presidio confidence threshold (default: 0.85)
- `ENTITIES_TO_PROTECT` — Presidio entity types to detect (default excludes `PERSON`, `DATE_TIME`, `NRP`, `LOCATION`, `URL` — see Detection Pipeline above)

See [PII Sanitization Configuration](../../operations/security/pii-sanitization-configuration.md) for operational details.

## Edge Cases

### Redis Unavailable

Registry works in-memory for the current turn. Consistent within the turn, not across turns. Logged as a warning. Acceptable degradation — cross-turn consistency is a quality improvement, not a correctness requirement.

### Concurrent Turns on Same Case

The turn's context is loaded by the service, before the engine's per-case lock (`_case_locks`, which is per process anyway), so two concurrent turns on one case (two tabs, two pods) each hold a snapshot. The save is a merge (`HSETNX` per entry), so neither can drop the other's entries: a later turn loads both, and reverses a placeholder either one registered. The same holds for the case title racing the turn after it.

### Single Registry Path

When `SANITIZE_PII=true`, all redaction flows through one `CaseRedactionContext` per turn of a case, applied at the LLM boundary only: the prompt, each tool result, and every other model call made on the turn's behalf. There is no "double redaction". Preprocessing does no PII redaction (a config's secrets aside, *What Redaction Does Not Touch*), and the Router's sanitizer sees only placeholders. When `SANITIZE_PII=false`, the context redacts nothing: treat everything typed or uploaded as visible to the model.

### Not Implemented: Redaction During Preprocessing

Preprocessing does no PII redaction (a config's secrets aside, *What Redaction Does Not Touch*). An upload's persisted summary and structural index hold raw content, as the upload itself does, and are redacted like any other prompt content when they reach an LLM. Redacting at extraction time, so that the persisted preprocessing artifacts carry placeholders rather than values, would be implemented if it is needed in the future. It would have to use the same case registry, or its placeholders would disagree with the ones the inference layer assigns.

### Placeholder in User Message

If a user types `<IP_ADDRESS_1>` in their message, `reverse()` would replace it with the original value. This is the correct behavior — the user is referencing a previously-seen entity.

## Where It Lives

| File | Role |
| --- | --- |
| `infrastructure/security/case_redaction.py` | `CaseRedactionContext`: the case-scoped registry, persisted in Redis |
| `infrastructure/security/redaction.py` | `DataSanitizer`, including `sanitize_text_with_registry()` and the Presidio settings wiring |
| `infrastructure/security/secrets/` | The [secret finder](#the-secret-finder), the one every consumer reads with; `reading.py` is how a consumer reads with it: the limits, the window, the splice. Standard library only, so the document preparation worker imports it (#2622) |
| `infrastructure/security/redaction_limits.py` | Counts the limits met, for the metric and `/admin/config/status` |
| `infrastructure/security/case_redaction.py` | `should_redact()`, the one redaction decision; `load_case_redaction()`, the case loader; `model_boundary_redaction()`, the knowledge-authoring paths' context |
| `infrastructure/security/model_content.py` | The send-site helpers, which redact and mint (#1998): `case_redacted()` / `case_redacted_messages()` on the case paths, `model_boundary_redacted()` on the knowledge-authoring paths |
| `modules/agent/domain/services/investigation_service/service.py` | Loads the turn's one context and hands it to every call on the turn's behalf; saves it after the route |
| `core/investigation/milestone_engine/generation.py` | Redacts the prompt and each tool result (`StructuredOutputGenerator`); puts the context on `ToolContext` |
| `core/investigation/milestone_engine/turn_completion.py` | Saves the registry (`_finalize_turn`) |
| `core/investigation/milestone_engine/terminal_turns.py` | The terminal Q&A path, on the turn's context |
| `modules/agent/tools/search_file_tool.py`, `find_entity_tool.py` | Find the address a placeholder stands for, as `deep_analysis` does (*Tool Arguments*) |
| `modules/agent/tools/document_qa_tool.py`, `core/preprocessing/tier2/local_service.py` | `case_evidence_search` synthesis and `deep_analysis`, sent through the turn's context |
| `core/investigation/intent_resolver.py`, `modules/agent/domain/services/out_of_band.py` | The intent classifier and the out-of-band triage and answer, sent through the turn's context |
| `modules/case/api/title_generation.py` | The case title: its own context through the loader; never reversed |
| `modules/agent/domain/services/investigation_service/turn_results.py` | Reverse-substitution (`_absorb_engine_result`) |
| `modules/knowledge/domain/services/conversion_service/`, `document_preprocessor.py` | Redact conversion's triage, analysis and generation calls |
| `container/providers/services.py` | Passes the sanitizer and the Redis client to the engine, and the sanitizer to the conversion service |
| `config/settings.py` | `redaction_registry_ttl_hours`, `entities_to_protect`, `min_score_threshold` |

## What Redaction Does Not Touch

- **Preprocessing**: builds summaries and structural indexes from raw content (see *Not Implemented* above), a config's secrets aside (Storage, below)
- **Context builder**: assembles raw content; the engine redacts downstream
- **Router**: its pass in `route()` stays as a safety net for LLM calls the engine layer does not redact
- **Tool implementations**: `search_file` and `deep_analysis` read raw content, and the engine redacts their results; a tool that calls a model itself redacts what it sends through the turn's context
- **Storage**: uploads, evidence and preprocessing artifacts are stored raw, never redacted at rest, except the extract of a config, or of an uncertain upload that may be one: the config extractor and the routes that store the upload in its place redact what the [secret finder](#the-secret-finder) reads, within the limits `data-preprocessing-design-specification.md` §2.4 states ("Secrets in content kept as uploaded", #3179)

## Testing

### Unit Tests

`tests/infrastructure/test_case_redaction.py` — 20 tests covering:

- Same IP across calls → same placeholder
- Different IPs → different placeholders
- `reverse()` restores all originals
- Longest-first replacement ordering
- Redis load/save round-trip
- Redis failure resilience
- `enabled=False` → no-op
- Custom TTL propagation
- `sanitize_text_with_registry()` consistency

`tests/infrastructure/test_redaction.py` — includes regression tests:

- `TestPasswordRegexWordBoundary` (5 tests): verifies compound tokens like `failed_password: 520` survive sanitization intact, while standalone `password=secret` is still redacted

`tests/unit/infrastructure/security/test_secrets_*.py` hold the finder: its rules, the acceptance rows and their floors.

`tests/unit/modules/agent/tools/test_search_finds_a_hidden_address_3710.py` holds what *Tool Arguments* says.

`tests/unit/infrastructure/security/test_analyzer_reads_json_3731.py` holds what the analyzer is sent of JSON.

`tests/unit/infrastructure/security/test_redaction_limit_callers.py` holds each caller to a limit met; `test_sanitizer_reading.py` pins the tool-result window, the turn's allowance, the threads and that our own prompts hold nothing to redact.

- `TestPresidioSettingsWiring` (4 tests): verifies settings injection, custom entity list honored, default entity list excludes `PERSON`/`DATE_TIME`/`NRP`/`LOCATION`/`URL`, default threshold is 0.85

### Integration Verification

Playbook scenario S6 (Cross-Evidence Correlation) with `SANITIZE_PII=true`:

- `failed_password: 520` survives intact where the structural index reaches the prompt (no `<PASSWORD_1>` corruption)
- No `<PERSON_N>` false positives on timestamps or log tokens
- IPs correctly redacted to `<IP_ADDRESS_N>` placeholders
- User-facing response shows real IPs (reverse-substituted)
- IPs from Linux_2k.log and OpenSSH_2k.log get different placeholders
- Response quality at parity with `SANITIZE_PII=false` runs
