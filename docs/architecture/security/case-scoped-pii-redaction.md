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

A new method on `DataSanitizer` identical to `_sanitize_text()` but accepting an external `entity_registry` instead of creating a fresh one. This is the integration point between case-scoped redaction and the existing PII detection pipeline (regex patterns + Presidio NLP).

The existing `sanitize()` and `_sanitize_text()` methods are unchanged.

### DataSanitizer Detection Pipeline

The sanitizer has two detection stages, both configurable through `ProtectionSettings`:

**Stage 1 — Regex patterns** (`regex_patterns`, which is `SANITIZER_PATTERNS`): `SECRET_PATTERNS`, the one secret-detection set (#1980), then `NETWORK_ADDRESS_PATTERNS` (internal IPs, MAC addresses). The secrets: private keys (a block without its END line too), connection URLs with credentials (postgres, mysql, mariadb, mongodb(+srv), redis(s), amqp(s), and `user:password@` in any other URL; the `://` written as is or as `:\/\/`, JSON's and a sed's escape, and a scheme glued after `-`, `+` or `.`, which stay in clear (#3291); after `:\/\/` a URL's userinfo ends at the next connection URL and its host is one first character, not a quote, `?` or `#`, and a backslash only when no quote follows it, then runs to a backslash, a quote or the next URL's scheme and separator, so each URL of a list is covered, while `://` is read as before; named limits, not read on the raw text (the decoded reading below reads them inside a literal it decodes): `\u002f` and a mixed `:/\/` or `:\//`; an escaped URL whose host starts with a quote, `?`, `#` or an escaped quote the decoded reading does not open (`\'`); a nested `:\\/\\/` in a literal that reading does not decode; and a scheme glued after a digit (`1-https://`), unless a masked round reads it after an address the sanitizer set redacts), GitHub, GitLab (`glpat-`) and Slack tokens, `sk-`/`pk-` keys, vendor tokens typed as API keys (#3174: Stripe `sk_`/`rk_` live and test keys and `whsec_` secrets, SendGrid `SG.` keys, Square `sq0atp-`/`sq0csp-`, Azure `AccountKey=`/`SharedAccessKey=` values and a Discord webhook URL's token; written with JSON's `\/` escape, an Azure key or a webhook URL is not read, and a `whsec_` secret is read up to the escaped slash when 20 or more body characters precede it, otherwise not at all; none of this applies when the JSON string holding the secret also holds an escaped quote: that string is decoded and each of these is read whole; a `whsec_` body runs over a Stripe `sk_`/`rk_` key glued to it by `/`, `+` or directly, and over a `whsec_`, Square, SendGrid, GitHub, GitLab, Slack or `sk-` token glued directly, so that token's body is not read, while a glued Azure `AccountKey=`, Discord webhook URL or `AKIA…` id is read; named limits), AWS key ids and context-anchored secret keys, JWTs, `Bearer` tokens, `Authorization: Basic` credentials, and `key <separator> value` for the password, secret, token and API-key families. The knowledge document preprocessor detects with `SECRET_PATTERNS` too, so a document and case content are scanned for the same secrets. Every path that redacts secrets reads `SECRET_PATTERNS`, the config extractor included ([data-preprocessing-design-specification.md](../data-processing/data-preprocessing-design-specification.md) Appendix B, #3174).

- Detection runs every pattern on the raw text, and the matches are merged into non-overlapping spans before anything is substituted (`find_redaction_spans`): what one path writes in place of a secret cannot change what is detected, and no placeholder wraps another.
- Then it runs again on the text with each span masked by a placeholder-shaped stand-in, until the spans stop growing, so one pass finds what a second pass over its own output would: redaction is idempotent, on the sanitizer's path and the preprocessor's alike. A match can need its neighbour gone — in `10.0.0.5password=hunter2` the keyword is glued to the address, and only once the address is a `<placeholder>` is it a key. Real text settles within three rounds; a crafted chain is cut at `_MAX_MASKED_ROUNDS` and each line still growing is redacted whole. Spans that only touch stay two.
- A keyed secret's span is its **value**: the key stays in clear (`id_token=<…>`), and so do a quoted value's quotes when they delimit it (`{"password": "<…>"}` is still JSON). An unquoted value is the whole run up to whitespace, as on main: an escaped `\n` inside it and closing brackets or quotes at its end are part of it (`{"msg": "password: x"}` loses its `"}`), so no tail of a secret is ever left in clear. A value that is a provider token (a JWT, an `sk-` key, a GitHub token) is typed by that token's own pattern, so one secret has one placeholder however it is spelled — bare, after `Bearer`, as `id_token=`, as `"access_token":`.
- A keyed secret is read after `=`, `=>`, `:` (`key:value`, `key : value`, `key: value`) or as a quoted key, optionally after `_`/`-` (`password_=`), on the same line. On the next line only in two cases: after `=` with nothing after it, the next line's first token, as main read it (`password=` then the value) — unless that line starts a key of its own; and after `key:` with nothing after it, a YAML continuation — the next line indented deeper than the key's line, and not a comment, a key or a list item — so `Enter password:` followed by a log line, or `token:` followed by `  # filled in by CI`, reads nothing. After `key:` a YAML block indicator (`|`, `>`, with a chomping `-`/`+` and an indentation digit, after up to two node properties such as `!!binary` or `&pw`, and with an optional comment) is not the value: the value is the block below it (#2025), every following line indented deeper than the key's line — for a `- key: |` list item, deeper than the key itself, so the item's sibling keys are not its body — with a run of blank lines only when a deeper line follows it. The span runs from the first body line's first non-blank character to the end of the last body line, so one placeholder stands at the body's indentation and the text stays YAML; an indicator with no body reads nothing, and a body that is, whole, one reference, or what a pass wrote (a placeholder or marker) followed by closing punctuation, as one pass leaves a provider token's `"}` (#3224), is not a secret — read by shape, so raw text of that shape is kept too (`[hunter2],`, `<A_0>,`), as main's same-line read keeps `password: [hunter2],` — so a second pass changes nothing. After `=`, `=>` or a flag an indicator is the value as before. A command-line flag (`--password value`) is one only when the word holding the key (`[A-Za-z0-9_.-]`) starts with `-`, or the key directly follows `--` (a long option glued to a word, so redacting or marking what precedes it does not change the verdict): `--db-password x` is a flag, so is one glued after punctuation (`"--password x"`, `;--password x`, `$(--password x)`), and the command names `get-login-password --region` and `rotate-secret \` are not (#2025). On a shell command line, every glued short flag `-p<password>` of a MySQL-family client is read as a flag's value, each its own span in one pass (#3175; MySQL takes the last). The client is a command word — after a blank, a path's `/`, a recipe's `@`, a plain key's `=` (not an option's: `--name=mysql`), or an escaped newline in a JSON string — and the read runs through its words, quoted arguments, placeholders and redirections included (`\"` is a literal quote), up to `|`, `;` or `&` outside quotes, and over at most one `\` continuation, one glued to a word or a value included (`-pS3cret\`, and `-p\` then the value on the next line); an escaped `\\` is part of a value, and a value ends before a `;`, `|` or `&` glued to the next client's bare name (`-pA;mysql …`), whose own password is then read. Glued to anything else (`-pA;/usr/bin/mysql …`), the separator and the word after it are part of the value and the read goes on through that command: its password is read on the same line and on the one continuation, and past it by the swallowed-key view below (#3181, #3229). A value is its whole shell word, bare characters and complete quoted parts alike (`-pa'b c'd`, and `\"` ones in a JSON string: `-pa\"b c\"d`), so a JSON string's closing quote glued to a value may take the rest of the line: over-redaction, never a tail in clear. A quoted argument (`mysql "-pS3cret"`, `\"-pS3cret\"` in a JSON string, `"-p S3cret"` from its blank) ends at its closing quote, and is exempt to there, only where that quote and the punctuation glued to it (`,`, `;`, `)`, `]`, `}`) end the word, and the next `-p` is then read. The word ends at a blank, a `\` continuation or the end of the text (`"-p3306";` and `"-p3306"; mysql -pB` keep `3306` exempt and read `B`), at `|` or `&` glued to a client's bare name (`"-pA"|mysql -pB` reads `A` and `B`), and, after a quoted argument, at a redirection that is not placeholder-shaped (`"-p${PW}"<dump.sql -pB` keeps `${PW}` exempt and reads `B`; `"-p${PW}"<x> -pB` reads `${PW}"<x>` and `B`). Otherwise its value runs on to the word's end (`"-pA","x"`, `"-p3306"x`, `-p"${PW}">o`), and the read goes on. How a `;` after a closing quote is read is pinned by `test_the_mysql_flags_stated_costs_hold` and `test_every_glued_value_of_a_mysql_command_is_read` in `tests/unit/infrastructure/security/test_secret_patterns_1980.py`. Inside closed quotes an exemption runs to the closing quote only, never to a blank (`"-p3306 S3cret"` is read). `"-p"` glued to its value (`"-p"S3cret`) reads the rest of the word. In a one-line argument list — a JSON or single-quoted array, or a YAML flow sequence (`test: ["CMD", "mysqladmin", "-uroot", "-pS3cret"]`, `[mysql, -pS3cret]`) — a client element, then any elements joined by `,`, then each `-p<password>` element is read (#3180): the value is the element's content after `-p`, blanks included (`\` escapes inside `"`, `''` is a quote inside `'`), its exemptions — a port, a status word, a reference or exactly one unnested spaced expression (`$(cat /x)`, `{{ … }}`, `${{ … }}`; a nested one is read, over-redaction) — end at the element's end, and an element holding a client before a `,` starts the next read. Prose such as `mysql, -pfoo` reads as a list: over-redaction, accepted. Not read yet: a list written one element per line and a YAML block list (`- mysqladmin` / `- -pS3cret`); a list inside a JSON string is read by the decoded reading below. `kubectl get -o yaml`, `-o json` and `docker inspect` write these forms, so most pasted machine output keeps such a password in clear until the multi-line read lands (#3180). `-p` alone (the password prompt), a value that is, whole, a port or a port mapping, and another tool's `-p` (`ssh -p 22`, `mkdir -p`) are not read; an exempt `-p` value ends the read, unless it is quoted (`"-p3306"`) or placeholder-shaped (`<…>`, `[REDACTED:…]`, a title's `[type]`), as a value a pass has already replaced is: such a `-p` word is read past, a raw `-p<password>` too. A word that names a MySQL client and is followed by a single-dash word starting with `p` reads that word the same way (`kubectl logs mysql -previous`): over-redaction, accepted. Like the keyed families (`names_a_value`), it is not part of the runbook body scan, which takes the decoded reading below for the shapes it scans. Any value is a secret except, as the WHOLE value, a word from a closed list kept minimal — each entry cited by a negative line that needs it (`yes`/`no`, `true`/`false`, `null`, `required`, `expired`, `n/a`, `incorrect`, `invalid_grant`, `changed`, `rotated`, `missing`, `not`, the type names `str` and `Optional[str]`, a masked `***…`, an empty `""`): `password: changeme` mid-sentence is a password, and `(using password: YES)` is not. A compound key — the keyword after any letter, digit or underscore (`db_password`, `clientSecret`, `PGPASSWORD`, `xpassword`) — takes the same separators but never a count of up to five digits, so `failed_password: 520` survives intact. A secret word may carry a suffix (#3201), on every keyed scope, in the config extractor's key rule and in the sanitizer's dict keys (`key_suffix`, the one key predicate; both keep `pwd`'s path exemption, the dict keys only for a key `pwd` alone reads, so `{"PWD": "/home/app"}` and `{"OLDPWD_PASSWORD2": "/x"}` are redacted): segments each starting at a run of `_`, `-`, `#` (`__`, `_#`), at `[` (closed by `]`, and not around a mark a title's scrub writes, `TITLE_MARKS` or a one-word type this grammar or the default entity list writes: `password_[path]` and `password_[password]` are no keys, `password[old]` is one), at a digit, at `.` before a digit, or at a lower-to-upper camel step (case-sensitive, so each hump is a segment), so `password2`, `password_old`, `password[0]`, `DB_PASSWORD__OLD`, `secretId` and `aws_secret_access_key` are secret keys. Every word of the keyed text families, the config extractor's key rule and the dict keys is stated once (`SECRET_KEY_WORDS`, #3276), with its descriptive segments and each reader's policy for it — its text family, the extractor's value guard, and the dict keys' placeholder, rule guard and whole tokens — and the text families, the extractor's key rule and the dict keys' rules and token sets are derived from that table. Text does not read `credentials` (a named limit: `java.naming.security.credentials=…` stays in clear there); the extractor and the dict keys read it by the same rule, so `private_key2` is read and `credentials_file` is not. The table adds two text families (#3276), each read in the second phase below, after every other pattern: upper-case `*_PASS` (`DB_PASS`, `RABBITMQ_DEFAULT_PASS`) and `passcode`, read only where the key ends at that word, in all three readers (`DB_PASS_FILE` and `X_PASS_RATE` stay clear; `DB_PASS_OLD` and `DB_PASS2` are a named limit, and `PROXY_PASS=http://…` is read, an over-read); and the `*_key` words (`access`, `private`, `signing`, `encryption`, `master`, `license`, `consumer`, `hmac`, `jwt`, `session`, `deploy` and `shared`, each with an optional `_` or `-`, `account` with one, and upper-case `APP`/`AUTH` with an optional `_`), typed as a secret, found at their trigger `key` and read from the word's start, with `id` among their descriptive segments in text, and never Azure's `AccountKey=` or `SharedAccessKey=`, which the provider shape reads. Their named limits: `pw` and `pswd` (`DB_PW`, `bind_pw`); lower-case `pass` forms (`auth_pass`, `smtp.pass`, bare `pass`); lower-case `app_key` and `auth_key` and glued `authkey`; a path-shaped secret under a `*_key` word, as under `pwd` (`/S3cr3tP4ss`, `/`-leading base64); a Kubernetes `namespace/name` under a `*_key` word, as under a secret or a token (`encryption_key: alias/my-kms-key`); and value shapes a `*_key` word reads (`signing_key: RS256`, `private_key: server.key`). Every span the first phase settles stands; what main's own second phase, masked rounds, decoded reading and swallowed view cover is held for them by census, not by construction. Two classes follow from it: a PEM block under a `*_key` word with text glued after it reads whole as a secret, coverage added (`license_key=-----BEGIN PRIVATE KEY-----;x`); and a value main covered only through a reading that any key at that place pre-empts stays clear, a named limit of the swallowed view, which reopens a span only at its last trigger (`user_passcode="q2W…==mysql -psecret": "<a>` leaves `<a>` clear, as `user_token` there does on main; no such value that no guard exempts was found). The suffix read is added beside main's read and never narrows it: each keyed family's three suffix patterns are patterns of their own, and every other pattern settles first, as main's set would, before they add their matches and all settle again, the suffix patterns in the masked rounds too (`find_redaction_spans`), so every span the rest of the set finds stands (main's, but for #3224's block exemption) and one pass is idempotent. In a key holding two secret words, each family that does not refuse the key reads it, and the first of them in the set's order (API key, password, secret, token, then the added families) sets the type: `password_token` is a password, `secret_token_name` a token (`secret` refuses its `name`), `token_secret` a secret, and `token_pwd=/home/app` a token, without `pwd`'s path exemption. A run of `_` or `-` may stand before the separator (`PASSWORD__=x`). The last segment decides: a key ending in a descriptive segment of its family is not one (`secret_id_ttl`, `secretKeyRef`, `token_type`), from a closed list kept minimal, each entry cited by a negative line (`token_limit: 128000` is spared by `limit`); `id` is listed only for a token (`token_id`) and `key` only for a password (`passwordKey`), never either for a secret or an API key, as Vault's `secretId` is a credential. A bare key whose suffix holds a letter takes the count guard, as a compound key does (`token_count: 5123`); a numeric or index suffix does not (`password2: 12345` is read). A suffix is read up to 80 characters, past six segments too. Not read, the named limits: a glued same-case word or a plural (`tokenizer`, `secretsmanager`, `imagePullSecrets`), ALLCAPS glue, `.` before a letter (`TokenService.java`), the bare word `key` in the sanitizer's dict keys (`key2`; `key` alone is read, as on main), a non-ASCII letter in a suffix (`password_é2`, which the sanitizer's dict keys read, as they split a key on it), the flag spelling (`--password2 x`), a suffix past 80 characters, a placeholder-shaped token whose one-word type is neither a title mark nor a type this grammar or the default entity list writes (`<Person_…>`, `<user_1>`), and that stands directly after a secret word or its boundary run, which becomes an index mark (`password_[person]`): the first scrub leaves its value as main does, a second scrub reads it, and the disclosure gate refuses a candidate that carries it (`test_an_unknown_type_mark_after_a_secret_word_is_the_named_limit`), and a suffixed key inside the value of a suffixed key of its family whose own value runs past that value's end (`password2: password_passwordless: hunter2` keeps `hunter2` in clear, as main does): reading it would take a second read of every value, quadratic uncapped. The tests are `SUFFIXED_KEYS`, `SUFFIX_LINES`, `test_every_closed_list_entry_is_needed_by_a_negative_line`, `test_a_suffixed_key_in_a_suffixed_value_is_the_named_limit` and `test_the_suffix_read_never_narrows_mains` in `tests/unit/infrastructure/security/test_secret_patterns_1980.py`, and their counterparts in `tests/unit/modules/preprocessing/extractors/test_config_extractor.py`. A value that refers to a secret is not one, again only as the whole value (`password=${{x` is a secret): `${VAR}`, `${{ … }}`, a command substitution `$(…)`, `{{ … }}`, `<your-password>`, a placeholder or marker a pass wrote (matched in the case it is written in), a SQL bind (`?`, `$2`, `:pwd`, `%s`), for `pwd` a path, and for a secret or token a Kubernetes `namespace/name`. Quoted, the whole value is the quoted text where the quotes delimit it, so a first word alone exempts nothing (`"no way out"` and `"${X} rest"` are read, and so are `"not provided"` and `"/home/app dir"`: over-redaction, accepted), and one spaced expression filling the quotes is a reference when its opening word has a reference's shape followed by a blank (`"$(cat /x)"`; `"$(/bin/echo x)"` is read) (#3231). Its named limits: a value whose quotes do not delimit it (`"no way out".`, `'no way out'"}`) is the run to its first blank, as main reads it (#3231's remainder); a quoted value that starts with what a pass wrote (`"<a> b c"`; except `[REDACTED]`, read as main reads it: `"[REDACTED] x"`, `-p[REDACTED]`), or whose closing `"}` a marker's shape follows, stays exempt: a lowercase bracketed word (`{"password":"no way out"}[info]`) and, as main exempts them too, the uppercase marks (`…}[REDACTED]`, `…}[PASSWORD_REDACTED]`, `…}[REDACTED:password]`). In `secret: "no mysql -u root password: x" -pS3cret db` main reads `x"` and `S3cret`; this reading takes the value with its closing quote (`no mysql -u root password: x"`) and leaves `S3cret` in clear (#3268). Other `-p` cases are pinned by the rows in `tests/unit/infrastructure/security/test_quoted_first_word_3231.py`. An escaped newline, tab or return (case-sensitive: `\N` escapes nothing), or a percent-encoded byte, before a key or a token is a boundary, as the character it encodes would be. Where a text holds a JSON-escaped quote (`\"`), each JSON string literal holding an escaped quote (JSON held in JSON; a run with only `\/`, `\n` or a path's backslashes is not) is also decoded and read the same way, its own literals in turn, four levels deep (`_DECODED_LEVELS`), and what that reading finds is redacted on the raw text, whole escapes, beside what the raw text reads: `{"log":"{\"password\":\"correct horse\"}"}` keeps no password in clear (#3212). It only adds, so a value the raw reading over-reads (`\"${DB_PASS}\""}`) is still over-read, and an escaped and an unescaped copy of one value take different keyed placeholders. A value run does not stop at a separator, so it can swallow the next key (`db_password=abc,password: hunter2` covers `abc,password:`), and no masked round reads a key inside a span. So once every reading above is done, one view of the text is also read (#3229), apart from them: in each span of their result, the part before the last trigger that starts in it (with the word that trigger is in, which an escape or a percent-encoded byte ends, as before any key), with up to four characters before the span (the outer key's separator), becomes a placeholder-shaped stand-in `<X…X>` and a blank, so the key is a key again and nothing reads the stand-in. The triggers are the shipped grammar's (`SANITIZER_PATTERNS`'s, but one holding a backslash, the URL shapes' `:\/\/` (#3291), a second-phase pattern's (an added family's `key` among them, #3276), and a `keyless` pattern's: a vendor token's, a token-scope pattern read on raw text without a key, so its trigger starts no key — `sg.` sits in `dmesg.` — though a keyed run may still cover its match, harmlessly), whatever set is read, searched case-blind where lower-casing moves an index (`İ`), so no character turns the view off. What the view finds from the first such key on is merged into that result afterwards, never fed back into its rounds: the union settles on its own, as a second pass would read it, starting from that result's spans whole, so it only adds: every character the readings above cover stays covered, and a span holding their spans takes the type of the first; a span the view finds glued to one of them joins it, so one placeholder stands where a second pass reads one value. `read_units` counts a text that can take the view twice: one holding two key triggers that do not overlap, an address's (`10.`) not among them; any other text is charged what it was, though a decoded level's view (below) can read it again. Each decoded level is read by the same view too: what it adds there is mapped back to the raw characters it was decoded from, whole escapes, and merged into the result the same way, never fed into a round, so a swallowed key written with escaped quotes (`{"log":"db_password=abc,\"password\": \"hunter2\" ok"}`) is read, four levels deep. A level holding fewer than two key triggers is not read again, though the levels below it still are, so a one-key JSON log line takes no extra read, `\u` escapes included; a level that is read costs one more reading of it and of each level below it, and one of its view. Its stated limits, read as main reads them: a key glued by a word character (`abc.password:`, `abc_password:`, `abc-password:`, `abc1password:`), a text holding fewer than two key triggers, a key with fewer than four characters before it back to the text's start or the previous such key (none in 92,400 fuzz readings), and a key quoted only by `\u0022` in a literal holding no `\"`, which is never decoded.
- Every pattern runs in time linear in the text: possessive or atomic quantifiers where one could re-split what it read, and no attempt reads past where the next would start. The growth tests in `tests/unit/infrastructure/security/test_secret_patterns_1980.py` pin each hostile shape found in review.

**Stage 2 — Presidio NLP** (`_apply_presidio()`): Sends text to Presidio Analyzer/Anonymizer services for NLP-based entity detection. Two settings control behavior:

- `entities_to_protect` — which entity types Presidio detects. Default excludes `PERSON`, `DATE_TIME`, `NRP`, `LOCATION`, and `URL` because spaCy NER (trained on prose) produces false positives on machine-generated log data (month abbreviations, hostnames, and syslog fields misclassified as person names).
- `min_score_threshold` — minimum confidence for Presidio detections (default: 0.85). Higher thresholds reduce false positives at the cost of missing some true PII.

Both values are read from `ProtectionSettings` in the constructor. The constructor always resolves settings via `get_settings()` if none are injected.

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

- **Sources.** Every title source (problem statement, evidence and file summaries, chat, description, the regenerate route's `hint`) passes `_scrub_title_source` first. That runs the sanitizer's in-process regex half on the raw text. The raw text comes first because a credential is detectable only whole: when `_sanitize_title_content` ran first, its email and path patterns cut credentials into fragments that nothing then matched. Each placeholder then becomes a type marker (`[password]`), and `_sanitize_title_content` runs last.
- **Candidates.** Every candidate then passes `_passes_disclosure_gate`, the sanitizer's full detection, with Presidio when the analyzer answers. This happens where a candidate is validated, so the fallback still runs, and once more right before the write. One generation shares a verdict memo, so each distinct candidate costs one detection.

A deployment whose posture is fail-open (`SANITIZE_PII=false` or `PROTECTION_FAIL_OPEN=true`) accepts regex-only detection while the analyzer errors, as every other redaction path does. Otherwise the gate fails closed. If the sanitizer is missing, raises, or answers with something that is not text, no title is written, and `POST /cases/{id}/title` answers 503.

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

The helper runs the sanitizer to a fixed point (at most six passes), so every copy of a title is one text whatever the sanitizer's own idempotence. The regex half has it since #1980 — a detection that needs its neighbour gone (`10.0.0.5password=hunter2`; the deepest, password waiting on IP waiting on MAC) settles inside one call — so such a title takes two calls: one that changes it and one that sees nothing change. A sanitizer that has not settled, that raises (`RedactionUnavailableError` under a fail-closed posture, `PseudonymKeyUnavailableError` in a cloud deployment with no key), that answers with something that is not text, or that is not wired, makes the helper raise `ItemTitleScrubUnavailable`. Every caller runs it before its first write, so nothing is left behind, and the API answers **503** with a generic detail (upload, update, convert, manual create, verify and scan), as `POST /cases/{id}/title` does for the case title gate (#1967). `POST /knowledge/scan` can answer it mid-walk: the files imported before the failing one stay imported. The conversion entry points refuse a deployment with no sanitizer before spending a model call.

The column cut comes **after** the scrub, and the cut text is scrubbed again until the two agree. A secret that straddles the column's length would otherwise be cut into a fragment no pattern matches. The item's title is cut to its `String(512)` at entry, so a title the item cannot hold never fails after the draft, job and upload rows are committed; the draft title and the stored upload file name are cut to their `String(255)`.

The KB pack is the one exemption: `kb_init` passes `shipped=True`, and `ingest_runbook` stores that title as written. A pack title is vendored, reviewed source, not user or model text. A redaction outage that begins after a healthy start (Presidio answering, then failing under a fail-closed posture) would otherwise raise out of the scrub and stop the platform corpus from seeding; a seed that starts with the analyzer already down runs regex-only and does not raise either way. The default is the scrub, and a test pins that no other call site passes `shipped`.

**A runbook body is never rewritten by redaction, on create or on update (#2012).** A title is a label; a body is procedure text, and redacting it cut commands: the sanitizer `update_document_metadata` used to run on an edit rewrote 20 of the 91 shipped bodies (`aws ecr get-login-password --region "$REGION"` became `get-login-password <PASSWORD_…> "$REGION"`, and every internal address became `<IP_ADDRESS_…>`). Instead, a body holding a live credential is **refused** with 422, before any row or vector is written: `enforce_runbook_security` (`runbook_validator.py`) refuses exactly what `find_security_hazards` reports as errors, at `ingest_runbook` for every non-shipped publish (upload, `verify_draft` of a template, conversion or case draft, including one whose `validation_passed` predates the check) and at `update_document_metadata` for every new body; `verify_draft` also checks the draft's own text first, so the lines named are the author's. Line endings are still normalised.

The credentials are the sanitizer's shape-detected patterns, every `SECRET_PATTERNS` entry with `names_a_value=False` (private keys, credential URLs, provider tokens, AWS keys, JWTs, bearer and basic credentials), selected by that attribute so a pattern added later is covered. Each detection is judged by its secret portion — a URL's userinfo password (a password that is a provider token's placeholder, `_URL_TOKEN_PLACEHOLDER_RE`, is judged by its filler), the value after an AWS secret key's separator, a fixed-prefix token's text after its prefix, a JWT's first three dot-separated parts (read through JWT characters only, so a query string or a JSON document after it is not its own), a private key's material (an error when its base64 runs of 16 or more characters sum to 40 or more, however the key is wrapped, spaced or `\n`-escaped; for a key with no END line, read on past the BEGIN line through blockquote markers and `#` comment lines to the first line holding none) — and a portion that is a placeholder is a warning, never a refusal. A placeholder here is strict: `<password>`, `${DB_PASS}`, `{{ x }}`, a `[REDACTED:…]` marker, `$UPPER_NAME`, `ghp_XXXX…`, `YOUR_TOKEN_HERE`, and the `your-`, `example` and `placeholder` words only with no digit; `$uperS3cret`, `example-Pr0d-pass` and `$(s3cretpw` are secrets. The refusal names each credential's type and line numbers, never its text, and tells the author to use a placeholder and rotate the credential. The keyed families (`password: x`, `--token x`) are not applied to bodies: on the shipped bodies 16 of their 17 lines were false positives. So an unquoted `password: hunter2` in a body is published as written (the validator's quoted `password = "…"` check still refuses one). The KB pack is exempt (`shipped=True`, `bootstrap/kb_init.py` only), and none of its 91 bodies holds an error. Drafts are validated by the same `find_security_hazards`, so a draft holding a credential fails validation and cannot be verified.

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
| `infrastructure/security/secret_patterns.py` | The regex pattern sets (`SECRET_PATTERNS`, `NETWORK_ADDRESS_PATTERNS`) and `find_redaction_spans()`; standard library only, so the document preparation worker imports it (#2622) |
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

`tests/unit/infrastructure/security/test_secret_patterns_1980.py` pins the pattern set both ways: every listed secret spelling is detected with its entity type on each path (the sanitizer, its regex half, the document preprocessor), and a corpus of ordinary incident text comes back unchanged except for the listed network identifiers.
- `TestPresidioSettingsWiring` (4 tests): verifies settings injection, custom entity list honored, default entity list excludes `PERSON`/`DATE_TIME`/`NRP`/`LOCATION`/`URL`, default threshold is 0.85

### Integration Verification

Playbook scenario S6 (Cross-Evidence Correlation) with `SANITIZE_PII=true`:

- `failed_password: 520` survives intact where the structural index reaches the prompt (no `<PASSWORD_1>` corruption)
- No `<PERSON_N>` false positives on timestamps or log tokens
- IPs correctly redacted to `<IP_ADDRESS_N>` placeholders
- User-facing response shows real IPs (reverse-substituted)
- IPs from Linux_2k.log and OpenSSH_2k.log get different placeholders
- Response quality at parity with `SANITIZE_PII=false` runs
