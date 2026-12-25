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
  ├─ LLM calls tool → execute → redact result with SAME registry → return to LLM
  │  (a tool that calls a model itself — kb_qa, case_evidence_search,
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
    async def cleanup()    # Delete Redis key (case closed)
```

**Key behaviors:**

- `sanitize()` delegates PII detection to `DataSanitizer.sanitize_text_with_registry()` but passes the case-scoped `_forward` registry so the same value always gets the same placeholder
- `reverse()` is one pass over the text whatever the registry's size (#3116): each `<...>` token is looked up in the reverse map, a token that is not a key is left as it is, and a replaced value is not scanned again, so an original that holds another placeholder keeps it
- Redis key: `redaction:registry:{case_id}`, a HASH: field `json.dumps([entity_type, value])`, value the placeholder. TTL: configurable (default 7 days), refreshed on every save of a case that has entries — so an active case's registry lives the TTL past its last turn
- If Redis is unavailable: works in-memory (consistent within turn, not across turns)
- If `enabled=False`: both methods return input unchanged (zero overhead)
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

`RedactionLimitReached` is a `RedactionUnavailableError`, so no caller falls back to the text it holds (`test_redaction_limit_callers.py` holds each to it). A turn, or a document conversion, answers **422 `REDACTION_LIMIT`** and says to send less; the analyzer is not involved, and a retry of the same text meets the limit again. A tool result is withheld alone, and the model is told so. A document the preparation cannot read whole is refused (`DOCUMENT_TOO_COMPLEX`). `faultmaven_redaction_limits_total{consumer,limit}` counts each, and the waits that ran out (`busy`), and `GET /admin/config/status` reports `features.redaction_within_limits`.

*A caller that keeps only the start of a text.* What names a secret can come after it (a Kubernetes Secret's `kind` follows its `data`), so such a caller reads the text's first 1,200,000 characters (`WINDOW_CHARS`) and, of a longer text, keeps no more than its first 143,232: 1,056,768 (`MARGIN_CHARS`) before the window's end. Tool results and title sources do. Named limit: a structure over 1 MiB that begins in those characters.

*Threads.* Every `async` caller redacts on the sanitizer's own threads (`in_redaction_pool`). A text over 20,000 characters is read only while it holds a slot, one for texts up to 200,000 characters and one for longer ones, and the shortest that waits is next, so slow texts sent over and over hold up an ordinary one by a single reading; and a call that may read one runs on threads of its own, so no short text waits behind it. The wait is its turn's time and ends with what the turn has left (30 s outside a turn). A text not read for the wait is withheld as a `RedactionUnavailableError`, as when the analyzer is down: it is not the text's fault, and it can be sent again. A task a turn starts is held to the turn's time until the turn ends.

*Dictionary keys.* A string or number under a key that names a secret is judged by the finder's own rule for a key and its value: a secret becomes `[TYPE_REDACTED]`, which enters no registry, and anything else is sanitized as text or comes back as it was, with its type. A list is judged by element. `true`, `false` and `null` are no secret. A key that says only `key` (`unseal_key`, `deploy_key`) hides a value that reads as a random token (`[KEY_REDACTED]`), and nothing else. A `{"name": "DB_PASSWORD", "value": …}` pair is not joined (named limit).

*Named limits of the finder.* `password=hunter2 10.0.0.5` hides both as one span, since an unquoted value may run to its line's end, and so does a sentence after `password=x`. `curl -u admin:10.0.0.5` hides nothing in a document. A database URL's user stays in clear.

- On a command line a value runs to its word's end, an operator glued inside it included (`-pTr0ub4dor&3`, since `ps` and a log print a quoted password bare), and the command named after the operator is read too. A `name=` after the operator is a pair of its own and stays in clear.
- In a URL's query a value ends at `#`; in a form's body it does not, though what is written as a tag (`<b>`) ends it there too.
- A command substitution or a template is a reference, whatever it holds (`password: "$(echo x9)"`).
- Sealed text (sops, Ansible Vault, `{cipher}`, sealed secrets, jasypt's `ENC(…)`) is made to be stored in the open and stays in clear.
- A client name glued to an address that is glued to another needs a second reading (`…:5510.0.0.5mysql -px`): titles are read until nothing changes, other text once.
- Reading a redacted text again may hide more: a client's name inside a hidden value no longer says that the line is a command. It never shows more.

**The regex grammar** (`secret_patterns.py`) still serves the preprocessing extractors, the config extractor, the runbook gate and the log renderer, and the sections below, to [One Context Per Turn](#one-context-per-turn), describe it. It is deleted when they move to the finder. Its secrets: private keys (a block without its END line too), connection URLs with credentials ([URLs](#urls)), GitHub, GitLab (`glpat-`) and Slack tokens, `sk-`/`pk-` keys, vendor tokens typed as API keys (#3174: Stripe `sk_`/`rk_` live and test keys and `whsec_` secrets, SendGrid `SG.` keys, Square `sq0atp-`/`sq0csp-`, Azure `AccountKey=`/`SharedAccessKey=` values and a Discord webhook URL's token; written with JSON's `\/` escape, an Azure key or a webhook URL is not read, and a `whsec_` secret is read up to the escaped slash when 20 or more body characters precede it, otherwise not at all; none of this applies when the JSON string holding the secret also holds an escaped quote: that string is decoded and each of these is read whole; a `whsec_` body runs over a Stripe `sk_`/`rk_` key glued to it by `/`, `+` or directly, and over a `whsec_`, Square, SendGrid, GitHub, GitLab, Slack or `sk-` token glued directly, so that token's body is not read, while a glued Azure `AccountKey=`, Discord webhook URL or `AKIA…` id is read; named limits), AWS key ids and context-anchored secret keys, JWTs, `Bearer` tokens, `Authorization: Basic` credentials, and `key <separator> value` for the password, secret, token and API-key families. Every path that redacts secrets reads `SECRET_PATTERNS`, the config extractor included ([data-preprocessing-design-specification.md](../data-processing/data-preprocessing-design-specification.md) Appendix B, #3174).

- Detection runs every pattern on the raw text, and the matches are merged into non-overlapping spans before anything is substituted (`find_redaction_spans`): what one path writes in place of a secret cannot change what is detected, and no placeholder wraps another.
- Then it runs again on the text with each span masked by a placeholder-shaped stand-in, until the spans stop growing, so one pass finds what a second pass over its own output would: redaction is idempotent, on the sanitizer's path and the preprocessor's alike. A match can need its neighbour gone — with the sanitizer set, which redacts addresses, in `10.0.0.5mysql -phunter2` the client name is glued to the address, and only once the address is a `<placeholder>` is it a command word. Real text settles within three rounds; a crafted chain is cut at `_MAX_MASKED_ROUNDS` and each line still growing is redacted whole. Spans that only touch stay two.
- A keyed secret's span is its **value**: the key stays in clear (`id_token=<…>`), and so do a quoted value's quotes when they delimit it (`{"password": "<…>"}` is still JSON). An unquoted value is the whole run up to whitespace, as on main: an escaped `\n` inside it and closing brackets or quotes at its end are part of it (`{"msg": "password: x"}` loses its `"}`), so no tail of a secret is ever left in clear. A value that is a provider token (a JWT, an `sk-` key, a GitHub token) is typed by that token's own pattern, so one secret has one placeholder however it is spelled — bare, after `Bearer`, as `id_token=`, as `"access_token":`.
- A keyed secret (`key <separator> value`) is read by the rules in [Keyed Secret Values](#keyed-secret-values) below: one extent rule, one exemption rule, and a section per reader.
- Every pattern runs in time linear in the text: possessive or atomic quantifiers where one could re-split what it read, and no attempt reads past where the next would start. The growth tests in `tests/unit/infrastructure/security/test_secret_patterns_1980.py` pin each hostile shape found in review.

**Stage 2 — Presidio NLP** (`_apply_presidio()`): Sends text to Presidio Analyzer/Anonymizer services for NLP-based entity detection. Two settings control behavior:

- `entities_to_protect` — which entity types Presidio detects. Default excludes `PERSON`, `DATE_TIME`, `NRP`, `LOCATION`, and `URL` because spaCy NER (trained on prose) produces false positives on machine-generated log data (month abbreviations, hostnames, and syslog fields misclassified as person names).
- `min_score_threshold` — minimum confidence for Presidio detections (default: 0.85). Higher thresholds reduce false positives at the cost of missing some true PII.

Both values are read from `ProtectionSettings` in the constructor. The constructor always resolves settings via `get_settings()` if none are injected.

#### URLs

A URL shape reads a URL's scheme, separator and userinfo, and stops at the userinfo's last `@` (#3303). The host after it stays in clear: host names are not secrets anywhere else in the set, and the sanitizer still redacts an internal address as its own span.

- **Shapes.**
  - `DATABASE_URL` covers postgres, mysql, mariadb, mongodb(+srv), redis(s) and amqp(s), with or without a password.
  - `CREDENTIAL_URL` covers `user:password@` in any other scheme.
  - A scheme glued after `-`, `+` or `.` is read, and the glue stays in clear (#3291). A scheme glued after a digit (`1-https://`) is not read, unless a masked round reads it after an address the sanitizer set redacts.
- **Separator.** `URL_SEPARATORS` states it once: `://`, `:\/\/` (JSON's and a sed's escape) and `:\//`. These spellings are the shapes' triggers too, so no reading depends on another URL in the text.
- **Userinfo.** In a connection URL, it runs to the last `@` before a blank or the next separator, and a user alone is read with or without a host after it (`mongodb://admin@`). In any other URL, the user may be empty and holds no `@`, and the password is one of two:
  - a run to its last `@` that holds no `/`, `?` or `#`;
  - a password holding `/`, read to its first `@`. It does not start where a port precedes the first `/` or a host list's `,` (digits, or a reference: `${PORT}`, `${PORT:-3000}`, `$PORT`, `$port`, `{port}`, `{{port}}`, `<port>`, `%PORT%`), and not after a user that opens an IPv6 literal.
- **Named limits, not read:**
  - a user alone (`https://<key>@o0.ingest.sentry.io/1`): a user name is not a credential;
  - `?` or `#` in a password outside the connection schemes: RFC 3986 ends the authority there;
  - `@` in a user outside them (`me@x.io:pw@h`): RFC 3986 writes it `%40`;
  - a password holding `@` before its first `/` (`u:ab@pw/x9@h`). It is read only to that `@`, because the alternative reads `https://u:tok@github.com/org/repo@v1` through its path; main read it to the `/`;
  - a password holding a separator (`postgres://u:a:\/\/b@db`): the userinfo ends at the separator, where main ended only at `://`;
  - a slash password whose first segment is empty, digits only or one of those references, or ends at a `,` (`u:123/pw@h`, `u:/pw@h`, `u:<x>/pw@h`, `u:8080,pw/x@h`); a mixed-case `$word` is no reference, so `u:$uperS3cret/x9@h` is read;
  - on the raw text, `\u003a`, `\u002f`, `:/\/` and a nested `:\\/\\/`. The decoded reading below reads them inside a literal it decodes;
  - a `:` or `@` written as an escape (`\x3a`, `\u{40}`, `\072`, `\N{COMMERCIAL AT}`, a percent or entity escape), and a password split by an escaped blank: the grammar decodes no escape into a delimiter;
  - a query parameter's secret after a slashless host (`db?pass=…`): it belongs to the keyed readers (#3268).
- **Named over-read.** A port that is neither digits nor a reference, whose blank-free run later holds `@` (`smb://server:share/dir/file@2x.png`), is read as a password, and the runbook gate refuses it.
- **Gate verdicts that moved**, ruled under the owner's delegation on #3303 (comments 7512708994 and 7514970419). What a named limit leaves unread was refused on main only beside a masking regex, through the reader G2c retired, and now warns there as it does alone. Beyond those:
  - A: a token inside a real URL password is reported once, under the URL's type;
  - B: a URL second in a list gets the verdict it gets alone;
  - C: beside a masking sed, a placeholder whose only error was the retired reader's warns;
  - D: beside a masking sed, a credential's error moves from the sed's line to its own;
  - E: a placeholder token in a URL with an empty user, a slash password, an empty host or a quoted host becomes the URL's error.

### Keyed Secret Values

A keyed secret is `key <separator> value` for the password, secret, token and API-key families. Its span is the **value**: the key stays in clear (`id_token=<…>`), and so do a quoted value's delimiters (`{"password": "<…>"}` is still JSON). This section states the rules once; a value is read by exactly one extent rule and judged by exactly one exemption rule (principle 13, *One Owner per Fact*). Each rule main does not meet yet is marked **not yet** with the issue that tracks it, and the case lists live in the tests each subsection names, not here.

#### Domain

The grammar owes a correct reading to its **domain** (#3496): a region a reader triggers on that tokenizes under one emitting format's grammar (a JSON array, a YAML flow or block sequence, a shell line whose quotes pair or that its writer cut (one quote left open to its end), a JSON, YAML, XML or HCL mapping, a dotenv, .properties or INI line value), and every corpus row and stored text. In the domain the oracle is the format's own value tokens.

- **Placed per character, by committed code, never by judgment** (`tests/eval/secret_grammar/domain.py`). Out of domain is the class of the two MySQL readers, the `-p` command reader and the argument-list reader, and of no other: a keyed value, a URL's password, a vendor token and another tool's value are always in domain. A character is **out of domain** only when both of these hold:
  1. **Its `-p` word is glued shut.** The character is in a `-p` value: `main`'s span holding it starts at a `-p` word's end or after only quotes and blanks (for a leak, the value itself starts within the `-p` word, with no blank or comma between, or after only quotes and blanks). And that `-p` word opens on the quote that closes a string an earlier `-p` word opened (`'-pab, "mysqldump",'-pS3cret'`). This holds read from the line's start and from every MySQL client word before the `-p` word (from the `[` of its list, when the client is a list element), and under each quote reading: an apostrophe after a letter or digit, and a `"` after a digit, read as a quote or as a letter; a single-quoted string with or without `\` escapes.
  2. **No reading names a well-formed token around it:** it is in no scalar a YAML or JSON parse completes (of the whole text, then of its line), in no string a JSON tokenizer completes from a `{` or `[` of its line, on no bare line value, and in its line's damaged zone (from the word holding the first quote that never closes to the line's end) under every quote reading: strict POSIX; an apostrophe between word characters as a letter; a contraction's or a plural possessive's as a letter; and each with `\`-escaped single quotes.

  So a quote left open to the line's end never moves a value out, wherever it opens: that is what a line cut by its writer holds. None of these alone moves a value out: an apostrophe, text before the client word, text after the value, or another line. A form with no parser here (XML, HCL) is in domain. Everything unproven is in domain.
- **An over-read** is proven only for the `-p` readers: a strict reading (the YAML or JSON parse, or POSIX words) shows that the first token of `main`'s span is a `-p` word or element that opens no expression (`$(`, `${`, a backtick or `{{`), and the character lies past that token and before a later `-p` flag or the first value the grammar reads in the rest of the text, read alone from where the `-p` value ends: its word's end, or its first blank, comma, control operator or escaped blank outside a quote opened before the `-p` (so a later password, of any reader, is always a loss; one inside the `-p` word is a loss too, since the proof starts past that word), not across a tab, and no reading holds the span's start and the character in one token. Covering more than the value token is an over-read, not a protected reading. Any other lost character in the domain is a loss.
- **The hard invariant** in the domain is no value character lost against `main`. A bare multi-word value's tail ([the extent rule](#the-extent-rule), rule 4) is an in-domain limit of the extent rule, not a loss.
- **Out of domain** is one named class: `main`'s reading is kept as it is, best effort. A finding there is listed in the PR under the class with the classifier's proof, not filed and not fixed, unless a corpus row, stored text or committed test shows it; a text shown to come from a named source joins the corpus instead. A crash, a hang or a cost bound is never in the class.
- **The bar** (the owner's rulings on #3268; #3496's rulings): `grammar_bar diff` fails the run on a corpus or stored-text loss or new idempotency failure, and on a `words` loss, as before. The nine random fuzz families never fail the run; they print in two groups, `in domain` (losses, over-reads, texts newly failing a replace shape) and `out of domain (the class)`, every finding with the reading that proved it. A new idempotency failure against `main` blocks the PR wherever it is shown, in or out of domain, so the class holds only failures `main` already has (`rereading_out_of_domain` places those). An in-domain fuzz value loss is fixed, or listed with the owner's evidence that no emitting format produces it, written by hand. An escaped variant of a fuzz text is out only when its source's characters and its own text are both proven out, so a value glued shut by a `"` is in domain once escaped (`\"` opens no string in its own text): the safe direction.

#### The extent rule

After a key and its separator, the value's first character decides which of four forms it is, but a member literal that ends its member (rule 4) is read before the list and quoted forms:

1. **A YAML block.** After `key:` only, a block indicator with nothing but a comment after it on the line: the block below it (see [The value on another line](#the-value-on-another-line)).
2. **A bracketed one-line list.** `[` with a matching `]` later on the line. `]` is the first `]` outside a quoted element; nesting is not tracked (named limit). Its content is the text between the brackets. A `[` inside it that is not a mark, a quoted element's included (`["a[b"]`), or a quote that does not close on the line, ends the list form, and the value is a run (named limits: an attempt reads no further than the next `[`, where the next key's list would start, so a line of keys that each open a list is read once).
3. **Quoted.** `"`, `'`, a JSON-escaped `\"` or a shell `$'…'`, with a matching closing quote on the line; a backslash escapes the next character. Typographic `“…”` and `‘…’` are quotes too, with no escapes; a second opener inside one leaves it unclosed. An escaped quote closes at the next quote of the same escape depth; a deeper quote is content, and a shallower quote first leaves it unclosed. `\'` is not a quote. Its content is the text between the quotes (`db_password: \"<DB_PASS>\"` is a reference). **A key that opens a string** (its word starts right after `"` or `'`, and no quote closes the key itself: `"MYSQL_ROOT_PASSWORD=no way out"`, `'spring.datasource.password=…'`) takes the rest of that string as its quoted value, up to the closing quote, a backslash escaping the next character other than a quote, and only where a delimiting tail follows that quote, in which `[` opens no next item (else the value is a run, as rule 4). A pass writes its mark at `[`: `"pwd:no "}10.0.0.5` is a run, and so is `"pwd:no "}[REDACTED:ip_address]` after it. A string whose rest holds a mark or placeholder beside other text (`"PASSWORD=[REDACTED] x"`) does not open either: it is read as a run, as main, so a second pass finds the pieces a first pass read; one that is a single mark opens, and is exempt. A quoted key (`"password": x`) opens nothing, and a key inside a string (`msg="user=bob password=…"`) does not start it: its value is a run.
4. **A run**, otherwise: the value up to the first blank. After a quoted key's `":`, a JSON literal (`true`, `false`, `null`, a number) or a placeholder or mark that ends its member (`,"`, or `}` or `]` then a blank, `,` or the end) is the value alone, whatever its first character: `{"password_set":true,"token":null}` holds two literals, not a run, and a pass's own mark there (`{"password":[REDACTED]},<p`) is its value alone, as the literal it replaced was (#3473). A multi-word value is carried by quoting it; a bare multi-word value's tail is a named limit (`password: hunter2 battery` covers `hunter2`).

An unclosed `[` or quote falls through to a run (`"ab cd` covers `"ab`, as main). So does an opened string holding an escaped quote, and one whose key's word starts more than 32 characters after the quote (named limits: `"PASSWORD=no \"way\" out"` covers nothing, as main). An escaped `\n` is content: `{"cfg": "password: Tr0ub4dor\nport: 5432"}` covers `Tr0ub4dor\nport: 5432`, an over-read.

- **Named (#3272), read as main reads them:** a quote that is not one of rule 3's (`PASSWORD=$"no way out"` covers `$"no`); an apostrophe inside a typographic quote (`password: ‘it’s secret’` covers `‘it’s`); a key word that ends a quoted value with the separator after the close (`password=$'al pha password' = S3cretQ9zz` covers the quoted text, as main reads the `'…'` form, and leaves `S3cretQ9zz` in clear).
- **Newly in clear (#3272):** after a member literal, the next member when it is not keyed (`{"secret":false,"value":"S3cretQ9xYz"}`, which main's run covered); a keyed next member is read (`{"password":true,"token":S3cretQ9zz}` covers `S3cretQ9zz}`). A JSON logger writes this shape; the literal is the key's whole value, so the next member is no longer swept into it. A member literal is judged as any value: `true`, `false` and `null` are exempt (`{"token":true,"z":1}`), a number is read (`{"password":12,"b":"c"}` covers `12`), and a compound key's count of up to five digits is exempt, as everywhere (`{"DB_PASSWORD":12345,"u":"b"}`, which main's run covered with the next member; `["DB_PASSWORD=12345"]`, as on main). After a mark that ends its member, a glued tail is in clear too, and so is a value read only because main's run swallowed that tail (#3473: `{"password":[REDACTED]},s3cret`, which main read as a list and its run; `{"password":[REDACTED]},=mysql -pS3cretQ9`, whose `S3cretQ9` main read by the swallowed-key view (#3229): it stands in `[REDACTED]},=`, the run's text before its last trigger, and a blank, so `mysql` reads as a command word), as main's first pass leaves both after the literal the mark replaced (`{"password":3600},s3cret` and `{"password":3600},=mysql -pS3cretQ9` cover only `3600`); a keyed neighbour is read (`{"password":[REDACTED]},token=abc123def` covers `abc123def`).

**The tail.** What is glued after a list's `]` or a quote's closing quote, up to the first blank, is the tail:

- **Delimiting:** the tail is empty, or only closing quotes and punctuation (`,;.)]}'"` and a backtick), or that punctuation then the next item (one or more of `,;)]}` followed by an opener `"'{[(`: `"hunter2","user":"bob"`, and so a mark a pass wrote, `"a b"}[REDACTED:ip_address]`; a placeholder there is a tail like any other, so `"a b"}<IP_ADDRESS_ab12>` is one value, as main). A quote opening a shell concatenation (`"'"` or `'"'`, as `shlex.quote` writes `'p@ss'"'"'w0rd'`) is not a next item: the tail is a run. The span is the content; the delimiters and the tail stay in clear.
- **Otherwise**, any other tail (`"ab"cd`, `"x",password=y`, `"hunter2":`; `:`, `!` and `?` are not closing punctuation): the content and the tail are one value, and the span runs from the opening delimiter to the end of the run, delimiters included, as main reads `"ab"cd`.
- **Named limit (the next item):** after a delimited value and its delimiting tail, nothing glued is the key's value, whatever opens it (`"`, `'`, `{`, `[`, `(`), a bracketed word and any text after it included: `password: [yes],"S3cret9"`, `password=[a],"b"`, `password: \"hunter2\","S3cret9"`, `password: \"hunter2\"}[info]S3cret` and `password: \"hunter2\",{S3cret!` leave what follows in clear. Main read the whole run after a list or an escaped quote; after a plain quote it already left it in clear (`password: "hunter2","S3cret9"`). A keyed next item is read (`password: \"yes\","token":"abc"`). No format writes an unkeyed item glued after a keyed value.

**A run's span** is the whole run, trailing punctuation included (`hunter2,`, `x"}`, so `{"msg": "user=bob password: x"}` loses its `"}`); the punctuation is dropped only for judging an exemption. A run is exempt when its content, the run whole, or its content with the first one or two of the closing brackets after it (`)`, `]`, `}`) is exempt, so a mark's own `]` and a reference's `)` count (`password: [REDACTED]]}`, `password=$(cat x))`). `:`, `!` and `?` are not trailing punctuation, so a status word before them is read where main exempted it (named over-read): `password: no!`, and in a colon chain, `login failed: token: expired: retry in 5s` reads `expired:`. The MySQL and list readers keep their own set (`_NOT_A_STATUS` admits `:!?`, so `-pno!` is exempt; their section below, #3355).

**Value characters.** For the grammar bar, a value's delimiters and a delimiting tail are not value characters: a span that leaves `"hunter2".`'s quotes and `.` in clear, where main covered them, loses nothing.

#### The exemption rule

An exemption is judged by a full match on the value's **content**: the quoted or list content, the block's body, or the run without its trailing punctuation. A value that only starts with an exempt shape is a secret (`password=${{x`, `password=<a>b`). The exempt shapes:

- **A status word**, from a closed list kept minimal, each entry cited by a negative line (`yes`/`no`, `true`/`false`, `null`, `required`, `expired`, `n/a`, `incorrect`, `invalid_grant`, `changed`, `rotated`, `missing`, `not`, `str`, `Optional[str]`, a masked `***…`), or an empty value (`""`, `''`, `[]`: nothing to read): `password: changeme` is a secret, `(using password: YES)` is not. `test_every_closed_list_entry_is_needed_by_a_negative_line`.
- **A count** of up to five digits, for a compound key or a suffix holding a letter (`failed_password: 520`, and before a backtick, `failed_password: 0` + backtick).
- **A reference** (`is_reference`): `${VAR}`, `${{ … }}`, `$(…)`, `{{ … }}`, `<your-password>`, a SQL bind (`?`, `$2`, `:pwd`, `%s`), and what a pass wrote (the mark grammar below). On a run, a spaced expression's opening (`{{`, `${{`, `$(` and a lower-case command word) is, whole, a reference, as main reads it; what is glued after the expression's closer is not judged (named limit: `password: {{ pw }}hunter2` stays in clear). Quoted, a spaced expression is a reference only when it is the whole content (`"$(cat /x)"`; `"$(/bin/echo x)"` is read). A quote nested in it closes the quoted value there, so `"$(echo "a b")"` and `"{{ include "db.password" . }}"` are read as the run that quote ends in (named over-read).
- **A path**, for `pwd` only (`is_path`), and **a Kubernetes `namespace/name`**, for a secret or a token.
- **A list** is exempt when it is empty or every element is exempt (a quoted element by its content); otherwise one span covers its whole content, brackets in clear. A mark is judged before the list form, so `[REDACTED]` is a mark, not a list.
- **What a pass wrote, in a block** (#3224): a block body that is, whole, a placeholder or mark followed by closing punctuation, as one pass leaves a provider token's `"}`, is not a secret. It is read by shape, so raw text of that shape is kept too (`<A_0>,`). `test_a_block_of_a_token_and_closing_punctuation_is_idempotent`.

A quoted value is judged whole, so a first word exempts nothing: `"no way out"`, `"${X} rest"`, `"/home/app dir"` and `"<PASSWORD_ab12> hunter2"` are read, and so, as intended over-redaction, are `"<a> b c"` and `"<P1> <P2>"`. An opened string's rest is judged as a quoted value is, and also as a run, less its trailing punctuation (`{"msg":"api_key: missing."}` is a status), so `echo "TOKEN=${{ secrets.T }}"` is a reference and, as intended over-redaction, `logger.info('token=%s user=%s', …)` and `{"message": "password: changed 2 days ago"}` are read.

**Not yet (#3277, #3278):** a path or a secret object's name under a `*_FILE` or `*SecretRef` key, `${VAR:?msg}` and Terraform `var.x` are redacted; whether each is exempt is judged by this same full match.

#### One mark grammar

What a pass writes, defined once and read the same way by the reference rule, the suffix reader's index-mark refusal, the MySQL reader and the list reader: a placeholder (`<PASSWORD_ab12>`), `[REDACTED]`, `[REDACTED:<type>]`, `[<TYPE>_REDACTED]`, and a title's `[<mark>]` for the marks the title scrub writes: `TITLE_MARKS`, and every type a placeholder carries, lower-cased (`<API_KEY_…>` becomes `[api_key]`; `_type_marker` in `title_generation.py`). Any other bracketed word is text: `password: [hunter2]` and `password: [info]` are secrets. The types are `PLACEHOLDER_TYPES` (`secret_patterns.py`), pinned against every pattern's type and the default entity list; a type configured beyond that list is not a mark (named limit: its title mark is read as a value). **Named limit:** a backtick does not open a value (a closing one delimits, above), so a reference or mark opened by one is read from the backtick to its first blank and replaced: `` `<PASSWORD_ab12>` ``, `` `${VAR}` ``, `` `[REDACTED]` ``, and `` `$(vault `` of `` `$(vault read x)` ``. Backtick substitution is not on the reference list. A second pass changes nothing.

#### Idempotency

One pass finds what a second pass over its own output would (see the masked rounds above). For keyed values: when a span from another reader covers either delimiter of a quoted keyed value, read or exempt, the merged span covers the whole value, both delimiters included, and runs on to the end of the run it ends in, so a second pass meets the key and one placeholder. A bare `[REDACTED]` is a mark, so a second pass reads nothing on its own shape, nor pairs a quoted value's quotes anew around one. **Named limit (#3257):** a run that swallows a later key ends where the run ends, so its merged span is not widened to that key's closing quote: `a_token=abc,password="a b" c` leaves the closing quote in clear. The value is covered, and a second pass changes nothing. **Named limit (#3268):** where a key and its separator end an opened string and punctuation then a quote follow the close (`"pwd:a pwd=")}"`), the closing quote also opens that key's value, so one pass reads the string and its tail as two values and a second pass reads them as one run: it redacts more, never less, and a third pass changes nothing. The cause is the merge's rule that a provider token keeps its span with only closing punctuation after it: the merge takes every span an earlier reading settled, whatever its type, as such a token, so the longer value a later reading finds there is dropped (#3273), apart from the joins whose found spans stand whole too: the views' and the open reading's (#3484). A provider token glued to the next key is also redacted further by a second pass, older than S2 (`pwd:<JWT>token="}` takes two placeholders, then one): there the rule reads the token's own match, which keeps its span so the token keeps its one placeholder. `test_a_key_ending_an_opened_string_is_redacted_further_by_a_second_pass`, `test_a_token_glued_to_a_key_is_redacted_further_by_a_second_pass`.

#### Keys

- **Separators.** A key is read before `=`, `=>`, `:` (`key:value`, `key : value`) or as a quoted key, optionally after `_`/`-` (`password_=`), and a run of `_` or `-` may stand before the separator (`PASSWORD__=x`).
- **Words.** Every word the keyed families, the config extractor's key rule and the sanitizer's dict keys read is stated once, in `SECRET_KEY_WORDS` (#3276), with its descriptive segments and each reader's policy; the families, the extractor's rule and the dict keys' rules and token sets are derived from it. The words text does not read (`credentials`, `access_key`, `private_key`, `signing_key`, `encryption_key`) take the same rule in the extractor and the dict keys. Upper-case `*_PASS` (`RABBITMQ_DEFAULT_PASS`) and `passcode` are read by every reader, only where the key ends at the word, or at one `_`/`-` after it (`DB_PASS_=`). They only add: in each reader, a key its other words read keeps that reading and its type (`SECRET_PASS` is SECRET in text and in the dict keys, `KEY_PASS` is KEY in the dict keys), and a key they alone read is PASSWORD, as the same key spelled with `PASSWORD` is, another word's value guard included (`OLDPWD_PASS=/home/app` is PASSWORD, as `OLDPWD_PASSWORD=/home/app` is), except where its value holds a span the rest of the set reads: the joined span keeps the leftmost such span's type (`Passcode=postgres://u:pw@10.0.0.5/db` is one DATABASE_URL span, where `PASSWORD` gives one PASSWORD span); `DB_PASS_FILE`, `X_PASS_RATE`, `DB_PASS2` and `DB_PASS_OLD` stay clear, and `PROXY_PASS` and `TEST_PASS` are read like any other `*_PASS` key, an over-read. Text reads them last (`RedactionPattern.added`): every other reading, the views and the header reading included, scans the set without them and settles as it would without them; then, on the lines holding one of their words, they are read on the raw text and on the text masked by every span, raw and at each decoded level, and joined, each family in turn in table order (#3494), so they only add. A join that grew the spans, the added families' or the views', is read to its fixed point (#3494): what the rest and each added family read in the text masked by the spans is joined, read until the spans stop changing, at most eight rounds. The pairs a mark opens are read too: where a pair's `name` is glued to a span (`AKIA…EXAMPLEname="DB_PASS" value="…"`), its mark would open the pair to a second pass, so the first reads it, and `read_units` charges it. Named limits: lower-case pass forms (`db_pass`), `pw` (`DB_PW`, `bind_pw`), `pswd`, a `*_PASS` written as a flag (`--DB_PASS value`), a dict key with a blank or `:` after the word (`"DB_PASS "`), which text reads, an added key that only a view would reopen (one inside a value run another key's reading swallowed): its value is as the rest of the reading leaves it, and a word written with a `\u` escape (`DB\u005fPASS`).
- **Documented `*AUTH` password variables** (#3494): `REDISCLI_AUTH` (redis-cli), `REDIS_AUTH` (Hyperf), `CONSUL_HTTP_AUTH` and `NOMAD_HTTP_AUTH` (`user:password`) are one more word the table adds, read as the `*_PASS` words are: by every reader, as PASSWORD, upper case, with a prefix (`MY_REDISCLI_AUTH=`, `--set env.REDISCLI_AUTH=`) and no suffix (`REDISCLI_AUTH_FILE` stays clear). It is a closed list, not the `*_AUTH` suffix: such a key often names a method (`PG_AUTH=md5`, `SMTP_AUTH=login`, `TLS_CLIENT_AUTH=require-and-verify`), and those stay clear. As a bare key it reads a count, and `REDIS_AUTH` over-reads `(null)`, `enabled`, `on`, `none` and `1`. Its triggers are in the pairs' gate (`_PAIR_GATE`) and not in `_KEY_TRIGGERS`, so the swallowed views cut where they did. Named limits: lower case (`rediscli_auth`, as `getenv` is case-sensitive) and a numbered name (`REDIS_1_AUTH`). The runbook gate is unchanged: it reads no keyed family, so `export REDISCLI_AUTH="…"` in a body is published as `DB_PASS="…"` is.
- **Escapes.** An escaped newline, tab or return (case-sensitive: `\N` escapes nothing), or a percent-encoded byte, before a key or a token is a boundary, as the character it encodes would be.
- **Compound keys.** The keyword after any letter, digit or underscore (`db_password`, `clientSecret`, `PGPASSWORD`) is a key; it never takes a count of up to five digits as its value (`failed_password: 520`).
- **Suffixes** (#3201): a secret word may carry segments, each starting at a run of `_`, `-` or `#`, at `[` (closed by `]`, and not around a mark a pass writes), at a digit, at `.` before a digit, or at a lower-to-upper camel step (`password2`, `password[0]`, `DB_PASSWORD__OLD`, `secretId`). The last segment decides: a key ending in a descriptive segment of its family is not one (`secret_id_ttl`, `token_type`), from a closed list, each entry cited by a negative line. A suffix with a letter takes the count guard; a numeric or index suffix does not (`password2: 12345` is read). In a key holding two secret words, the first family in the set's order (API key, password, secret, token) that does not refuse the key sets the type. The suffix patterns are a second phase: every other pattern settles first, as main's set would, then they add their matches and all settle again (`find_redaction_spans`), so every span the rest finds stands (main's, but for #3224's block exemption) and the suffix read never narrows main's. In `token_pwd=/home/app` the token family sets the type and `pwd`'s path exemption does not apply (`test_a_key_holding_two_secret_words_takes_the_first_family_reading_it`).
- **Named limits (keys):** a glued same-case word or a plural (`tokenizer`, `imagePullSecrets`), ALLCAPS glue, `.` before a letter (`TokenService.java`), the bare word `key` in the dict keys, a non-ASCII letter in a suffix (`password_é2`, which the dict keys read, as they split a key on it), the flag spelling (`--password2 x`), a suffix past `SUFFIX_CAP` (80) characters, and an unknown-type placeholder directly after a secret word (`password_[person]`, `test_an_unknown_type_mark_after_a_secret_word_is_the_named_limit`). A suffixed key inside the value of a suffixed key of its family is read by the swallowed-key view, a quoted value included (`password2: password_passwordless: hunter2`, `password_old=password2="x y z"`; `_KEYS_IN_A_SUFFIXED_VALUE`). `credentials` is no text key, a dotted properties key included (`java.naming.security.credentials=…`, #3276; Words, above).
- **The dict keys keep `pwd`'s path exemption only for a key `pwd` alone reads**, so `{"PWD": "/home/app"}` and `{"OLDPWD_PASSWORD2": "/x"}` are redacted (`tests/infrastructure/test_redaction.py`).
- **Pinned by:** `SUFFIXED_KEYS`, `SUFFIX_LINES`, `test_every_closed_list_entry_is_needed_by_a_negative_line`, `test_the_suffix_read_never_narrows_mains` (`test_secret_patterns_1980.py`), `test_secret_key_words_3276.py`, `test_auth_key_words_3494.py`, and `test_config_extractor.py`.

#### The value on another line

- After `=` with nothing after it on the line: the next line's first token, unless that line starts a key of its own.
- After `key:` with nothing after it: a YAML continuation, the next line indented deeper and not a comment, a key or a list item (`token:` then `  # filled in by CI` reads nothing).
- After `key:`, a YAML block indicator (`|`, `>`, chomping and indentation digits, up to two node properties, an optional comment) is not the value: the block below it is (#2025), every following line deeper than the key's line (deeper than the key itself for a `- key: |` item), blank lines only before a deeper line. One span from the first body line's first non-blank character to the end of its last line. An indicator with no body reads nothing. After `=`, `=>` or a flag an indicator is the value.
- **Pinned by:** `test_a_value_on_the_next_line_is_read`, `test_a_yaml_block_is_one_span_of_its_body`, `test_blocks_are_idempotent_on_both_paths` and their neighbours in `test_secret_patterns_1980.py`.

#### The key as a sibling field's value

- In kubectl's `env` and `httpHeaders` entries, a HAR header, an XML `<property>` and an HCL block, the key is the value of a `name` field and the secret the value of its sibling `value` field (#3274). **A pair is redacted exactly when `<K>: <V>` written directly is, in the same set**: `PASSWORD_FILE` / `/run/secrets/pw` is read and `LOG_LEVEL` / `debug` is not, and a metric or parameter name the key words read is over-read as its direct spelling is (`password_resets_total` / `982341`).
- **Read** (`_pair_regions` in `secret_patterns.py`): a `name` field holding one key-shaped word with a key trigger, then directly its sibling `value` field, white space being the format's own (blanks and line breaks wherever it allows them, around `=` and after the `value` separator included): in a YAML block mapping (`value:` on a later line, at the column of `name`; the `name` line may end in a ` #` comment, and only blank or comment-only lines stand between); a `:` mapping (a JSON object, its `\"` form, a YAML flow mapping, a Python or Node repr), where the field names' quote and the key word's quote are each `"`, `\"`, `'` or none, and an unquoted `name` counts only directly after the mapping's `{` or `,`; and `=` fields (an XML tag's attributes, HCL). `valueFrom` is never `value`.
- **How:** in a view of the text each pair's `value` token is written as its key word, and the set reads it, as `_viewed` reads every view: raw, then masked where the spans mask a value character, with `twice` asked once a call. A span maps back clipped to the value's characters, from its separator's end to its line's end (one piece for overlapping values: a line's, or one nested in another's) and, in a YAML block, on to the first non-blank line no deeper than `value`, so a block scalar under `value: |-` is read whole. A block ends by indentation alone, and no pair removes or limits another: every pair is read where it stands, inside another pair's value or block included, so a pair inside a block the set reads whole adds nothing to it; finding the block ends reads each line at most once, however deep the nesting. A key word never starts or ends a span; one a span runs over (a pair nested in a value read whole) is covered as its token. Whether a span masks a value character is decided reading each character once, overlapping values merged. What it reads stands whole in the join, and a span holding a span of the main reading takes its type (`"10.0.0.5,"` under `API_KEY` is one IP_ADDRESS span). As written directly, a plain value is read to its first blank (#3273), so a value kubectl wraps onto a deeper line is read in its first line, and the XML and flow spellings cover their closer (`"V"/>`, `V}`). One difference: a provider token with closing punctuation inside its quotes is not idempotent written directly (`{"API_KEY": "ghp_…,"}`: a second pass reads the `,`); as a pair it is read whole, under the token's type.
- **The config extractor** (`_entry` in `config_extractor.py`) reads a parsed mapping, not the text: in a mapping holding a string `name` and a sibling `value`, the `value` entry is judged under the name exactly as `{<name>: <value>}` would be, before the numbers fast path, and prints under `value`, `name` unchanged. A parsed mapping has no order, so there `value` before `name` is read.
- **Named limits (pairs)**, each pinned with its value in clear: `value` before `name` (in text); a member between them; a wrapped continuation line; a single-quoted value holding `''`, beyond its first blank; diff-prefixed lines; the `Name`/`Value` and `key`/`value` spellings, and a comma between `=` fields (`E(name="K", value="v")`); a pair inside an encoded string whose line breaks are escapes (`json.dumps` of a YAML env list, #3471); escape levels deeper than `\"`. And, pinned with its value covered: a pair whose value the set's own reading takes up to its closing quote may be read past the value on the same line, and such a glued line may take more than one pass to settle (#3472). And, pinned by its rows (`ENCLOSED`): what a pair's reading covers outside its own value, before or after it, is kept wherever it lies in another gated pair's value or block, so that coverage can depend on an enclosing pair's name, and gated can differ from ungated there; no character of a pair's own value is lost, and the read only adds to main's. "Gated = ungated" is claimed only for pairs inside no other pair's value or block: a later pair on a line lies inside the earlier pair's value, which runs to the line's end, and so does a pair inside another pair's one-line quoted value (#3474).
- **Cost:** `read_units` charges a text holding a pair twice its pair view's count (the raw and the masked reading), at the text's nesting levels. Measured, no pair shape costs more per charged unit than main's worst. The runbook gate reads the view with its shapes, so a runbook holding an `Authorization` / `Basic …` pair is refused, as `Authorization: Basic …` is.
- **Pinned by:** `test_sibling_name_value_3274.py`, and `test_config_extractor.py` for the extractor.

#### Flags

A command-line flag (`--password value`) is a key only when the word holding the key starts with `-` or the key directly follows `--`: `--db-password hunter2Zq` and `;--password hunter2Zq` are flags (a value shaped like a word is not taken: `--password x` reads nothing); the command names `get-login-password --region` and `rotate-secret \` are not (#2025). `test_a_flag_glued_after_punctuation_is_read`, `test_a_command_name_is_not_a_flag`.

#### The MySQL `-p` reader

- A MySQL-family client is a command word (after a blank, a path's `/`, a recipe's `@`, a plain key's `=`, or an escaped newline in a JSON string). Its words are read up to `|`, `;` or `&` outside quotes and over at most one `\` continuation, and every glued `-p<password>` is its own span (#3175; MySQL takes the last).
- A value is its whole shell word, bare and quoted parts alike (`-pa'b c'd`); a quoted argument (`"-pS3cret"`) ends at its closing quote where that quote and its closing punctuation end the word. A separator glued to the next client's bare name (`-pA;mysql …`) ends the value; glued to anything else the read goes on through that command (#3181), and past its line through the swallowed-key view.
- Not read: `-p` alone, a value that is, whole, a port or a port mapping, another tool's `-p` (`ssh -p 22`). An exempt `-p` value ends the strict read of a command unless it is quoted or what a pass wrote; the open reading steps over it (below). The list reader's walk steps over a `-p` element its flag's judge exempts (#3480).
- **Its own extent and exemption** (#3355): a quoted `-p` argument, and the argument-list reader's quoted element, are read by this reader's own extent (`_COMMAND_VALUE`, `_LIST_NEXT_FLAG`), not the keyed extent rule, and judged by its own lookahead (`_not_the_whole_value`), which reading past a placeholder needs (`mysql -p[REDACTED] -pS3cret db` reads `S3cret`). Its policies are its own: case as typed (`-pYES` is read), `:`, `!` and `?` end a status (`-pno!` is exempt), a port is exempt (`-p3306`), and so is a quoted spaced expression (`-p"$(/bin/echo x)"`). Both readers read the one mark grammar.
- Over-redaction, accepted: a word naming a client followed by a single-dash word starting with `p` (`kubectl logs mysql -previous`).
- **Two readings** (#3355). What they read past a `-p` word [glued shut](#domain) is `main`'s best effort, not an obligation of this section. A command line with a quote its line leaves unpaired, a redirect glued to a quote (`mysql"<x.sql`) or an exempt glued `-p` has more than one defensible parse, and a regex reader takes one. The **strict reading** is the two readers as stated here and above. The **open reading** is the same pattern set through the same pipeline (masked rounds, decoded levels, late write and views), each of the two readers replaced by an open twin derived from its source (`_open_twin`) that reads an unpaired quote as a run character, ends a word at every attempt start, steps over a glued `-p` its judge exempts, and reads a list element opening with an unpaired quote as a bare one. The strict reading tries each twin beside its reader, on every text it tries the reader on (`_scans`), and the open reading runs once the two read a text differently; until then it would read as the strict one does. Its spans are joined to the strict reading's (`_joined`), each standing whole as a view's does, and settled with both readers wherever the open reading reads a span not inside one of the strict reading's; a span inside a strict one adds nothing, and the strict spans stand as they are. Wherever both read one value, its span runs to the further end of the two (`mysql -p3306 [mysql, "-pS3cret"]"` covers `S3cret"]"`, and `mysql -p3306 [mysql, -pS3cret]` covers `S3cret]`), so a second pass reads no further (#3484), a provider-token value excepted (#3287). The join only appends candidates and the merge drops none of the strict reading's, so **every character the strict reading covers stays covered, by construction, and the open reading only adds**: `mysql -u root "unclosed -pS3cret`, `mysql "-p'no way out' -pOther db`, `mysql -e "token: x" " -pS3cret`, `mysql -p3306 -pS3cret`, `secret: "no mysql -u root password: x" -pS3cret db` and `[mysql, -u, "root, -pS3cret]` read the password, and `mysql -pX$(echo 'a)b') -p'Q r'` keeps the strict reading's `Q r`. The open command reader also reads a bare `-p` value that is one spaced expression and a glued tail (`mysql -p$(cat /x)S3cret db` reads `$(cat /x)S3cret`; `-p$(cat /x)` stays exempt), where reading it cannot move its walk: an opening the judge exempts, its expression to its closer on one line, then a tail, with no quote, `\` or second opening in either, and the word ending as a value's does. **Named limits of the command reader**, each read as main reads it: such a value with a quote or `\` in its word, or a quote glued after its tail (`sh -c "mysql -p$(cat /x)S3cret"` reads nothing); an opening whose blank is a `\`-newline (`-p$(cat\⏎/x)S3cret`, read at a decoded level only); and a quoted `-p` value across a line break, read to the end of its first line's word (`-p"S3 \⏎cret"` covers `"S3`). **Named limits of the list reader**, in both readings: its walk to a later `-p` ends at a mark a pass wrote in a bare element (`[mysql, -u[REDACTED], -pS3cret]` reads nothing, `["mysql", "-p[REDACTED]", "-pS3cret"]` reads `S3cret`) or in a value (`[mysql, -pab[REDACTED]cd]` reads `ab`); at a `-p` element that opens with a quote nothing pairs (`[mysql, "-pfoo, -pS3cret]`); and at a brace in a bare element (`[mysql, -p${PW}, -pS3cret]` reads nothing, `["mysql", "-p${PW}", "-pabc123"]` reads `abc123`). A single-quoted element ends at a `\'`: its grammar reads only YAML's `''` as a quote, not a Python repr's escape, so `['mysql', '-p"a\'b', 'db']` reads `"a\` and leaves `b` in clear, with or without `'-p3306'` before it. A `-p` element its flag's judge exempts is stepped over as any other element, so the list reads as it would with that element's `-p` written `-u` (#3480). Stepping over it is safe where reading on in the open twin was not (#3412): the walk steps over exactly the elements the flag refuses, so every later value it reads is the strict reading's own, and the open reading's spans stand whole in the join (#3484), so a second pass reads nothing further. Reading on in the open twin stays rejected: where every span the open reading reads lies inside a strict one, the join is not settled, so the twin never reads the text the union masks. **Cost:** a text whose two parses read alike is read once. A second reading is charged by the caller before it is made (`find_redaction_spans`'s `twice`: the extractor's budget). No shape costs more per charged unit than main's worst (`read_units`). **Past the budget it fails closed**, as main redacts any text the grammar may match and cannot read: a value or list whose second reading does not fit is redacted whole and sets `read_budget_reached`. A key=value file's content is a text like any other: where its second reading does not fit, it is unread, every pair of it is redacted whole and `read_budget_reached` is set. So a key=value file that fits one reading and not two (about 44 to 87 KB with no dropped line) and holds a line of two parses is redacted whole and flagged (`read_budget_reached`): it prints as the fully-redacted warning, or an INI file with sections as its skeleton with every section, key and value `[REDACTED]`; the same file with no such line is read once and prints as on main, and no partial reading is ever printed (`test_mysql_readers_3355.py`, `test_config_extractor.py`).
- Like the keyed families (`names_a_value`), this reader is not part of the runbook body scan, which takes the decoded levels for the shapes it scans.
- **Cost** (#3355): an attempt can start at a client glued to a quote and `<` or `>` (`mysql"<x`), and no earlier attempt stops there. So the drivers share one walk of the line's word boundaries among the attempts (`_reads_on`): a boundary where a walk found no `-p` ends a later walk, and the reader still decides every match, so the spans are the reader's own (`test_client_reader_walk_3355.py`; growth: `client-redirect-*`).
- **Pinned by:** `test_the_mysql_flags_stated_costs_hold`, `test_every_glued_value_of_a_mysql_command_is_read` (`test_secret_patterns_1980.py`).

#### The one-line argument-list reader

- In a JSON or single-quoted array or a YAML flow sequence (`["CMD", "mysqladmin", "-pS3cret"]`), a client element, then elements joined by `,`, then each `-p<password>` element is read (#3180): the element's content after `-p`, blanks included; its exemptions (a port, a status word, a reference, exactly one unnested spaced expression) end at the element's end. The walk to a later `-p` steps over a `-p` element the flag's own judge exempts (#3480): `["mysql", "-p3306", "-pS3cret"]` reads `S3cret`.
- Over-redaction, accepted: prose such as `mysql, -pfoo`; a nested spaced expression; another tool's `-p` after a client element (`[docker, compose, exec, mysql, -p3306, -pmyproject]` reads `myproject`, `["nmap", "mysql", "-p3306", "-p-"]` reads `-`).
- Over lines (#3180), a YAML block list and a JSON array of strings are read by the argument-list rule (`_list_regions` and `_list_reads` in `secret_patterns.py`). The rows of `test_list_regions_3180.py` specify what is read, and `item_stands` there owns whether `_list_regions` may read a block item. What it reads stands whole in the join (`_viewed`, #3274): `- -p10.0.0.5,` is one span, where the address alone left the `,` to a second pass. The same walk reads both, so an exempt `-p` item is stepped over (#3480).
- **Named limits** (#3180), each with its rows under its name in `COSTS` in `test_list_regions_3180.py`: a command split over `command:` and `args:`; a sequence opened on its parent's dash; a comment line between items; a blank line between items; a block-scalar or flow item, or a bare dash, between; a list over lines inside a JSON string; bare argument lines, one to a line; an item behind a prefix, such as a diff's or a plan's `+`; an array continued with a backslash; a tab after an item's dash; an anchored, tagged or alias item; an array element that is no string; an array holding another blank; a single-quoted array or a flow sequence over lines; a double-quoted item continued over lines; a block list with a lone `\r` between two items; a block list whose first item follows another line break on its line; an array with no `\n` between its brackets; an item after which `item_stands` is false; an item holding a `\r`; an item holding another YAML line break; prose items.
- **Pinned by:** `test_a_list_or_quoted_value_is_read_to_its_end`, `test_a_list_reads_what_its_shell_form_reads`.

#### The decoded levels

- Where a text holds a JSON-escaped quote (`\"`), each JSON string literal holding one (JSON held in JSON) is decoded and read the same way, its own literals in turn, `_DECODED_LEVELS` (4) deep (#3212); what it finds is redacted on the raw characters, whole escapes. A run with only `\/`, `\n` or a path's backslashes is not decoded.
- It only adds: a value the raw reading over-reads is still over-read, and an escaped and an unescaped copy of one value take different keyed placeholders.
- A decoded value cut at a line break, its quote left open, is written after the round's other values settle, and only where they leave it uncovered (#3355): written with them, it would mask text a read under their marks takes whole (`mysql \"secret\": ;x -p'correct horse\ndb'`, where `;x` masked makes the line a command and `'correct` alone would cut `-p`'s quote).
- **Named limit:** a quoted `-p` value holding a JSON newline whose quotes are written as `\u` escapes (`-p\u0027correct horse\ndb\u0027`) is read to its first word, as main reads it (#3355).
- **Pinned by:** `test_decoded_reading_3212.py`.

#### The swallowed-key view

- A run does not stop at a separator, so it can swallow the next key (`db_password=abc,password: hunter2` covers `abc,password:`), and no masked round reads a key inside a span. So, once every reading above is done, one view is read (#3229): in each span, the part before the last key trigger that starts in it (and up to four characters before the span) becomes a placeholder-shaped stand-in, so that key is a key again. What the view finds is merged into the result, never fed back into the rounds, so it only adds; a span holding the result's spans takes the type of the first, and a span glued to one joins it. Each decoded level is read by the view too, mapped back to the raw characters.
- **Standing, by decision (#3273).** A bare value is a run to whitespace by design, so the readings in this section are its standing reading of a key inside that run, not passes awaiting retirement: switched off one at a time, at each decoded level too, each leaves in clear a value the reading with it covers. `RedactionPattern.keyless` exists only to keep the vendor-token triggers out of their trigger set.
- **A private key's header is no key** (#3276). `private key` is a key trigger only because the private key patterns declare their header's words, so where it is a span's last trigger the view stands in up to the header and the key before it stays swallowed (`password=abc\nuser_token: token2=…-----BEGIN PRIVATE KEY-----hunter2`). A second reading, made beside the view and never instead of it, cuts each span at its last other trigger, in any letter case the patterns read. It is read only for a text where the header moves a cut at or after that reading's first stand-in, at each decoded level too, and merged last, after the second view below, so every reading settles as it does without it and every character they cover stays covered. A typed span that abuts the value it reads joins that value's span, as a glued span does (one span fewer, the same characters).
- **A key at the span's first character** (#3311), a key glued to it by a word character included (`db_password=abc.password: hunter2`), is a key again when the span runs to its first blank and a word holding a key trigger, and its separator, end right before it within 80 characters (`user_token=AWS_SECRET_ACCESS_KEY: hunter2`). A second view, read from the spans every reading above settled, blanks that separator (with a quote before it) and nothing else, and reads from it to the line's end, every such line in one pass, joined as the decoded literals are (`_BETWEEN`), so no read crosses into the next line. The block and line patterns are not read in it: their value is on a line the view does not hold. A read of it stands only from the line's first such key on, short of the line's end (a `\r` before the newline included), and touching at most one span it is given (a read ending in a separator it blanked touches the span after it), so every span stands, typed as it was; what a decoded level's second view adds is mapped and merged as the first view's is, so a span it joins to two takes the first one's type. It is merged after every reading but the header reading above, raw and at each decoded level, so everything before it settles as it would without it and every merge after keeps what it is given whole: the second view never costs a character. A quoted value is read (`pwd=pwd= "hunter2"`), its closing quote left to the merge rule (#3257).
- **Named limits** (read as main reads them, each pinned with its value in clear): a text holding fewer than two key triggers; a key with fewer than four characters before it back to the text's start or the previous such key; a key at the first character of a span that does not run to its first blank (a span inside quotes, `x.password:"password" = hunter2`); a value on the line after the reopened key's `=` (`user_token=token=\n  hunter2`); a key behind a non-word character or an escape at its span's start (the `>` of a glued `=>`, an opening quote, a literal `\t`), which is the first view's (a value glued after a private key's header is read by the header reading above); a read that would join two spans (`user_token=token:"hunter2 password=abc hunter3"` leaves `hunter3`); and a key quoted only by `\u0022` in a literal holding no `\"`, which is never decoded.
- **Cost:** `read_units` charges a text that can take the view three times: the text, the view and the second view; a decoded level holding fewer than two key triggers is not read again. A text in which a private key's header word moves a cut takes a fourth reading, the header reading above, which is not charged. Charged so, the worst cost per unit is no higher than the worst before the second view, over the linear-time test's hostile shapes, each also under a private key's header and with a reopened key on every line, and over one span of many headers (measured in #3311's and #3276's PRs).
- **Pinned by:** `test_swallowed_keys_3229.py`, `test_decoded_swallowed_keys_3229.py`, `test_key_at_span_start_3311.py`.

### One Context Per Turn

**File:** `modules/agent/domain/services/investigation_service/service.py`

`InvestigationService.prepare_turn()` loads the turn's context once, through `load_case_redaction()`, and hands the SAME instance to every model call it makes on the turn's behalf (#1956): the intent classifier (`IntentResolver.resolve`), the out-of-band triage and answer, and `MilestoneEngine.process_turn(redaction_ctx=...)`, which passes it to the turn's generation, the terminal Q&A path and the `ToolContext` its tools run with. One load, one registry, one reverse. Two contexts on one case key would each hold a snapshot, and whichever saved last would drop the other's new entries. A direct engine call (no context handed in) loads the case's own through the same loader.

### Model Calls on a Turn's Behalf

Every send site redacts what it sends through the turn's context, at the send: `messages = await case_redacted_messages(..., redaction_ctx)`, then `route_model_call(router, messages=messages)`. The helpers (`infrastructure/security/model_content.py`, #1998) require the context and return minted values (`ModelText`), which the model boundary checks at runtime; there is no `None` pass-through. `route_model_call` (`infrastructure/llm/dispatch.py`, #1998 P2) is the one way production code reaches a router: it runs the boundary's content check before any router, a test's double included, and REFUSES a raw send at the line that made it, before any network I/O (`RawModelContentRefused`, #1998 P3; there is no warn path), as it refuses a keyword `route()` does not declare (`system=` would pass a test's double and fail the real router with a bare `TypeError`). The seam and the dispatch are imported under their own names and only ever called, and only `router.py` reads a registry's `route_request` (rules A3 and S2 of the dispatch lexical test), so the census below sees every send. A lexical rule (S in `tests/unit/architecture/test_model_dispatch_lexical_1998.py`) flags `.route` read anywhere else, with no file exempt: the knowledge-authoring sites moved onto the seam in #1998 P2b. A refusal is a programming error and never a reason to fall back: every handler between a send site and its request or job boundary re-raises it, and `tests/unit/architecture/test_model_refusal_propagates_1998.py` is the guard — a lexical census of every function that names the seam or the dispatch, each driven from its boundary (the turn, a route, a detached job) with the real seam refusing its sends, plus a rule that a send-site function's own broad handlers sit behind `except RawModelContentRefused: raise`. The turn route's post-commit auto-title is side work with its own boundary: the turn has committed, so a refusal there is recorded at ERROR under its class, no fallback title is written, and the turn's response stands (a 500 would answer for a committed turn, and an unkeyed retry would run it twice). A route answers a refusal as a 500 `SERVICE_ERROR`, never as the AI provider's failure. In the test suite a raw send raises at the send; a test that sends unminted content on purpose asserts the refusal (`tests/model_content.py`'s `refusal_pattern`).

In the engine's tool loop every message is minted: the base prompt by `case_redacted` once, at the top of `_generate_structured_output_inner`; each tool result by `case_redacted` before it is cut to the cap (the cut keeps it minted: `text_budget.fixed_text_like` mints the markers it joins, from a closed set it checks — the end markers, the code fences, the elision notice with only its count — and raises on anything else); the model's own reply, echoed back, by `model_output`, in the OpenAI chat shape whatever the server answered in; and the fixed text — the DA system instruction, the recovery nudge, the elision marker, the schema instruction — by `non_case_text`, each site declared in `tests/unit/architecture/test_non_case_text_census_1998.py`.

| Call | Carries | Reversed |
| --- | --- | --- |
| `case_evidence_search` / `kb_qa` synthesis (`DocumentQATool.answer_question`) | case evidence chunks (stored raw) / KB chunks | in the engine's final reply, from the registry the call filled |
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

The credentials are the sanitizer's shape-detected patterns, every `SECRET_PATTERNS` entry with `names_a_value=False` (private keys, credential URLs, provider tokens, AWS keys, JWTs, bearer and basic credentials), selected by that attribute, so a pattern added later is detected. Each detection is judged by its secret portion, which the pattern that found it states (#3296 G2a): its `prefix`, a fixed-prefix token's, its credential the text after it (every pattern's prefix in one case-blind reading, `TOKEN_PREFIX_RE`, which a bearer or basic credential starting with one is read by too), or its `parts`, a regex over the span with its JSON escapes decoded whose groups are a URL's `user` and `password` (the password is judged, or an HTTP URL's user (`git+http` and `git+https` too) where the password is GitHub's literal `x-oauth-basic`, the token-as-user clone form (#3292; any other scheme's password, a database's, is its credential whatever it reads); either is judged by what follows a provider token's prefix, `_URL_TOKEN_PREFIX_RE`, a bare prefix whole, #3296 G2b) or the `portion` after an AWS secret key's separator. A span its `parts` do not read is judged whole. Read past the span: a JWT's first three dot-separated parts (read through JWT characters only, so a query string or a JSON document after it is not its own), a private key's material (an error when its base64 runs of 16 or more characters sum to 40 or more, however the key is wrapped, spaced or `\n`-escaped; for a key with no END line, read on past the BEGIN line through blockquote markers and `#` comment lines to the first line holding none) — and a portion that is a placeholder is a warning, never a refusal. A pattern added later states its `prefix` or `parts`, so its placeholder warns with no gate edit, and a span known only by its type (a merged span's head) is read by its type's one `parts` reading: a type whose shape patterns state two, or state one on some only, refuses to load, as does a `*_URL` type stating none or a reading whose groups are not a URL's `user` and `password` or another type's `portion`. A span its `parts` read with no `user` or `portion` is judged whole too. The gate decides only placeholder or not, against one vocabulary for every shape's portion (`_is_placeholder`, #3296 G2b). The keyed values are judged by a vocabulary of their own (`_value_is_placeholder`), kept apart because the slots differ: a quoted keyed value that is `$SuperSecret` is a shell read (#3015), while a shape's portion that starts with `$` can be the secret itself (#1980); the forms are stated at `_SHAPE_PLACEHOLDER_RE`. The gate's one remaining list of its own is the URL userinfo's provider prefixes, `_URL_TOKEN_PREFIX_RE`: case-sensitive, not the grammar's `TOKEN_PREFIX_RE`. Not yet (#3293). `_shape_match`'s glue and `_masks`' userinfo reading stay, on the grammar's `URL_GLUE` and `SHAPE_PARTS`. **The masking-regex rule** (#3240, #3248, #3281): a URL detection whose own userinfo is a masking regex (the `https://[^:]+:[^@]+@` of `sed -E 's|https://[^:]+:[^@]+@|https://***@|'`) warns. The regex is read over the URL's whole userinfo, as `DATABASE_URL` reads one (`URL_USERINFO`), so a class holding an `@` (`[^@/]+`) is one token, and it is judged where it is written: JSON-escaped, `\/`-escaped or in a double-quoted shell string, it warns as its raw form does. Named limit: a replacement that writes an `@` right after the regex's (`s|https://[^:]+:[^@]+@|***@|`) is read into the URL's userinfo, which the regex then does not reach, so it is refused, as on main. The credential such a sed would rewrite is refused as any other, as the grammar reads it ([URLs](#urls)). The gate holds no URL reader of its own: #3296's stage G2c retired it (#3303), so a URL the grammar does not read is a named limit of both. **Acceptance:** a change to the gate or the grammar recaptures the gate's direction fuzz, whose docstring states what it enforces (`tests/eval/runbook_gate/direction_fuzz.py`). A placeholder here is strict: `<password>`, `${DB_PASS}`, `{{ x }}`, a `[REDACTED:…]` marker, `$UPPER_NAME`, `ghp_XXXX…`, `YOUR_TOKEN_HERE`, and the `your-`, `example` and `placeholder` words only with no digit; `$uperS3cret`, `example-Pr0d-pass` and `$(s3cretpw` are secrets. A portion that can print a literal is not a placeholder, whatever reference it sits in: a backtick, a `$(` with a printing command (the keyed values' #3015 rule, now read in a shape's portion too), or a `{{…}}` template with a rendering stage (one starting with a quote, or with `print`, `printf`, `println` or `default`) that holds a word character, outside printf verbs, between its first and last quote (#3362, `_prints_a_literal`). So in a URL's password `{{"hunter2"}}`, `{{.Values.pw|default"s3cret"}}` and `<$(echo${IFS}hunter2)>` are secrets, while `{{index.Values"pw"}}` and `<$(cat${IFS}s)>` are references. The refusal names each credential's type and line numbers, never its text, and tells the author to use a placeholder and rotate the credential. The keyed families (`password: x`, `--token x`) are not applied to bodies: on the shipped bodies 16 of their 17 lines were false positives. So an unquoted `password: hunter2` in a body is published as written (the validator's quoted `password = "…"` check still refuses one). The KB pack is exempt (`shipped=True`, `bootstrap/kb_init.py` only), and none of its 91 bodies holds an error. Drafts are validated by the same `find_security_hazards`, so a draft holding a credential fails validation and cannot be verified.

## Configuration

Two settings control whether redaction is active:

- `PROTECTION_ENABLED=true/false` (default: `false`) — master toggle for protection features
- `SANITIZE_PII=true/false` (default: `false`) — controls PII redaction before LLM calls

Both must be enabled for full PII protection. When both are `false` (the default for standalone, self-hosted deployments), Presidio health checks are skipped entirely at startup — no connection attempts are made to Presidio services.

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

When `SANITIZE_PII=true`, all redaction flows through one `CaseRedactionContext` per turn of a case, applied at the LLM boundary only: the prompt, each tool result, and every other model call made on the turn's behalf. There is no "double redaction". Preprocessing does no PII redaction (a config's secrets aside, *What Redaction Does Not Touch*), and the Router's sanitizer sees only placeholders. When `SANITIZE_PII=false`, no redaction occurs at any layer.

### Not Implemented: Redaction During Preprocessing

Preprocessing does no PII redaction (a config's secrets aside, *What Redaction Does Not Touch*). An upload's persisted summary and structural index hold raw content, as the upload itself does, and are redacted like any other prompt content when they reach an LLM. Redacting at extraction time, so that the persisted preprocessing artifacts carry placeholders rather than values, would be implemented if it is needed in the future. It would have to use the same case registry, or its placeholders would disagree with the ones the inference layer assigns.

### Placeholder in User Message

If a user types `<IP_ADDRESS_1>` in their message, `reverse()` would replace it with the original value. This is the correct behavior — the user is referencing a previously-seen entity.

## Where It Lives

| File | Role |
| --- | --- |
| `infrastructure/security/case_redaction.py` | `CaseRedactionContext`: the case-scoped registry, persisted in Redis |
| `infrastructure/security/redaction.py` | `DataSanitizer`, including `sanitize_text_with_registry()` and the Presidio settings wiring |
| `infrastructure/security/secrets/` | The single-pass secret finder; `reading.py` is how a consumer reads with it: the limits, the window, the splice. Standard library only, so the document preparation worker imports it (#2622) |
| `infrastructure/security/redaction_limits.py` | Counts the limits met, for the metric and `/admin/config/status` |
| `infrastructure/security/secret_patterns.py` | The regex grammar the extractors, the config extractor, the runbook gate and the log renderer still read with |
| `infrastructure/security/case_redaction.py` | `should_redact()`, the one redaction decision; `load_case_redaction()`, the case loader; `model_boundary_redaction()`, the knowledge-authoring paths' context |
| `infrastructure/security/model_content.py` | The send-site helpers, which redact and mint (#1998): `case_redacted()` / `case_redacted_messages()` on the case paths, `model_boundary_redacted()` on the knowledge-authoring paths |
| `modules/agent/domain/services/investigation_service/service.py` | Loads the turn's one context and hands it to every call on the turn's behalf; saves it after the route |
| `core/investigation/milestone_engine/generation.py` | Redacts the prompt and each tool result (`StructuredOutputGenerator`); puts the context on `ToolContext` |
| `core/investigation/milestone_engine/turn_completion.py` | Saves the registry (`_finalize_turn`) |
| `core/investigation/milestone_engine/terminal_turns.py` | The terminal Q&A path, on the turn's context |
| `modules/agent/tools/document_qa_tool.py`, `core/preprocessing/tier2/local_service.py` | `kb_qa` / `case_evidence_search` synthesis and `deep_analysis`, sent through the turn's context |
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
- **Storage**: uploads, evidence and preprocessing artifacts are stored raw, never redacted at rest, except the extract of a config, or of an uncertain upload that may be one: the config extractor redacts its secrets, and the routes that store the upload in its place redact the shared grammar's spans, within the limits `data-preprocessing-design-specification.md` §2.4 states ("Secrets in content kept as uploaded", #3179)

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

`tests/unit/infrastructure/security/test_secret_patterns_1980.py` pins the regex grammar both ways: every listed secret spelling is detected with its entity type on each path the grammar still has, and a corpus of ordinary incident text comes back unchanged except for the listed network identifiers.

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
