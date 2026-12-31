# Case deletion

What `DELETE /api/v1/cases/{case_id}` does, when it refuses, and what it can
still miss, how the knowledge base's draft and document deletes purge their
LLM traces the same way, and how an authored document's delete finishes once it
has started. [Erasing a personal tenant](#erasing-a-personal-tenant-3569) uses all of them.
The full contract of each answer is in the generated
[API reference](../reference/api/README.md).

## What a delete clears

Only the case's creator may delete it. The delete writes a record of what it will
do, clears every store that holds the case's data, marks the case as being deleted,
clears the stores again and deletes the row ([the order](#the-order-of-a-delete-3566)).
The stores:

- its LLM traces in Opik, where a trace backend is configured (#2102);
- the session pointers to the case;
- its runbook conversion jobs and drafts (a published runbook is kept);
- its uploaded files;
- its evidence search index (the `case_{case_id}` ChromaDB collection);
- its PII redaction registry;
- the answers cached for replay (`Idempotency-Key`) of the requests that acted
  on the case, as each route declares (#2624).

Then the row goes, in one transaction with its team shares and a
`case_deleted` audit row. If a store cannot be cleared before the mark, the delete
answers **500** `DELETE_CASE_ERROR` and keeps the case, so a retry can finish it
(#1016). Until that retry, a live case can be left with some of its files gone.

### LLM traces

Spans hold no content (#2616 K0): no prompt, no response, and no exception
message or traceback; a failed call shows only its class, as
`metadata.error_class`. `OPIK_CAPTURE_CONTENT=true` stops the process at
startup, and `GET /admin/config/status` reports `trace_backend.capture_content`.
The trace store has no retention bound: none can be verified through Opik's
API (#2700). Traces written before #2669 (PR #2698) keep their prompts,
responses and exception text until an operator
[purges them](#purging-the-traces-written-before-2698) or deletes the Opik
project. The eraser below still runs for them.

Each trace and span of a model call for a case is tagged with the case and its
enterprise, and the delete finds them by those tags. The traces clear first, so
a trace backend that is down when a delete starts leaves the case untouched. The delete sends what this
replica holds for the backend, including traces it parked after a connection
failure, then searches traces and spans, then deletes. No purge is queued for
later, so the delete fails when:

- the backend cannot be reached (a trace is still parked after the send), or
  the queued traces, or a replay of parked ones already running, are not sent
  in time;
- the Opik SDK's replay database cannot be read: it lasts until that worker
  restarts, and `GET /admin/config/status` shows it as `parked_messages: null`;
- the Opik SDK's replay path has changed (an SDK upgrade moved the internals
  the delete reads);
- the backend answers an error, or pages that disagree with their total;
- `OPIK_ENABLED` and a backend URL are set but this process did not configure
  tracing: the Opik SDK is not installed, configuring it raised, or the
  process never configured it;
- the erase takes longer than 60 s.

A trace search for a project the backend does not have answers 404, which is
nothing to delete only after the same backend lists its projects and none has
exactly the configured name; anything else fails the delete (#2588). That
check cannot tell a backend URL or workspace that changed after the traces
were written (#2581).

With `OPIK_TRACK_DISABLE=true` a delete still purges: the flag stops new spans,
and the traces already recorded can still be deleted.

Without `OPIK_ENABLED` and a backend URL, no process records a trace, and the
audit row names `llm_traces` under `not_configured`.

### Purging the traces written before #2698

`fm-purge-traces` counts, then deletes, the traces and spans that started
before `--before` in the configured project, across enterprises: traces before
#2578 carry no tags. Run it in each deployment that ever ran an image older
than #2698, once per backend URL, workspace and project that received traces,
selected by `OPIK_URL_OVERRIDE` (or `OPIK_USE_LOCAL` and `OPIK_LOCAL_URL`),
`COMET_WORKSPACE` and `OPIK_PROJECT_NAME`. Nothing else removes traces left
behind by a changed URL, workspace or project (#2581).

1. Choose `--before`, with its UTC offset, from the deployment's rollout
   history: any time after the last process from an older image (pod, job or
   CronJob, a rollback included) stopped. A later cutoff costs only telemetry:
   no trace since #2698 holds content, and no trace a newer replica parks
   (#2573) does either.
2. `fm-purge-traces --before <time>` prints the backend, workspace, project
   and the traces and spans it would delete.
3. `fm-purge-traces --before <time> --delete --confirm-project <project>`
   prints them before and after the delete, and then counts the traces and
   spans anywhere in the project that carry error text, expecting 0. That
   count sees only failed calls: a prompt or response of a call that
   succeeded after a cutoff that is too early is invisible to it, and no
   filter asks for a non-empty input. Only step 1 rules those out.
4. Record the counts in the deployment's change record.

Exit 1 is a refusal, a project the backend does not have, or a failure when
nothing was deleted or with a 4xx other than 408 or 429: read the error before
running it again. Exit 3: run it again; it is idempotent, and the backend
deletes spans after it answers. Exit 4: error text remains, so the cutoff is
too early. Deleted rows are no longer served by the backend, but
ClickHouse keeps them in its parts until a merge, and in backups: deleting the
Opik project is the complete alternative.

## Draft and document deletes (#2575)

Each model call that carries an uploaded document's text (its triage, its
analysis, and each failure mode's generation) is tagged with the document's
conversion and its enterprise. Only a document or case conversion makes model
calls, and its job records the failure modes they worked on; a template, a
directory scan and a direct upload (`POST /api/v1/knowledge/documents`) record
none, have no traces, and their deletes purge nothing. Three operations purge a
conversion's traces, with the same steps and refusals as a case delete:

- `DELETE /api/v1/knowledge/conversions/{conversion_id}/drafts/{draft_id}`
  purges the draft's conversion. A refusal answers **500** "Failed to delete
  draft" and leaves the draft as it was.
- `DELETE /api/v1/knowledge/documents/{document_id}` purges the conversion of
  each draft that names the document, read under the caller's row-level
  security, before it clears anything else. A refusal answers **500** "Failed to
  delete document" and leaves the document as it was, unless another request has
  marked it meanwhile ([below](#the-delete-of-an-authored-document-3566)). The
  document's `source_url` plays no part, as the
  uploader writes it. A document that no draft names purges nothing: a built-in,
  whose delete only unpublishes it, or a runbook published from a case whose
  drafts that case's delete removed.
  `POST /api/v1/knowledge/documents/bulk-delete` purges each conversion once
  for the whole batch. After the first refusal, a document whose conversion is
  not yet purged is reported in `errors`, unchanged, without contacting the
  backend again; one with nothing left to purge is still deleted.
- `fm-reset-kb` purges the conversion of each draft naming a runbook, and with
  `--all-drafts` every conversion that made model calls, one with no draft
  included, before it writes anything. A refusal exits 1 with nothing written.
  With a trace backend configured, a conversion that made model calls and was not
  purged, written before the reset or since, is kept, and so is a runbook published
  from it meanwhile.

The traces go before any row changes, and no database transaction is open
while the backend is called. The unit is the conversion, not the draft: every
failure mode's prompt holds the whole document, so deleting one of a
conversion's drafts also deletes the traces of the drafts beside it.

These deletes need no in-flight gate: a conversion's model calls all finish
before its draft rows exist, so none of its traces can land after a delete
that found them. They write no audit row. A document delete's `completed` record
counts `llm_traces` only when tracing is configured. A knowledge service composed without an
eraser fails every purge rather than skip it.

## The delete of an authored document (#3566)

A built-in runbook is unpublished, in one statement. Any other document is deleted
as a case is ([below](#the-order-of-a-delete-3566)), with no tombstone and no
lease, and marked before its vectors are cleared, so that a delete that stops never
leaves a live document that no search finds:

1. The `requested` record: who asked, and the document.
2. The LLM traces of its conversions.
3. The mark, `knowledge_items.deleting_since`. The same transaction discards the
   drafts the document was published from and releases their case's conversion, so
   the runbook can be uploaded, or the case converted, again.
4. Its vectors.
5. In one transaction: those drafts, text included; each of their conversions that
   no other document and no other undiscarded draft uses, with its source file's
   row; its team shares; the document; and the `completed` record, which names the
   drafts, conversions and source files.

| The delete stops | Answer | The document |
|---|---|---|
| at step 1, unconfirmed within 30 s | **503** `KNOWLEDGE_DELETE_UNAVAILABLE` + `Retry-After` | Stays; nothing was cleared. |
| before the mark, for another reason | **500** "Failed to delete document" | Stays as it was, searchable, apart from its conversions' LLM traces. |
| at the mark, when PostgreSQL did not confirm its COMMIT and the document, read again, is not marked or cannot be read | **500** `KNOWLEDGE_DELETE_OUTCOME_UNKNOWN`, no `Retry-After` | Marked or not. Deleting it again is safe. |
| after the mark, for any reason, the vector store down included | **202**, no body | Marked, and finished by a retry or the next pass (below); or gone already. |

When the document cannot be read at all, before any of this, nothing was changed: the
answer is **503** `DATABASE_UNAVAILABLE`, with no `Retry-After`, when the database
could not be reached or did not answer in time, else **500**. **404** says only that
there is no such document or that the caller may not see it.

Before one of the first three answers the document is read again. Another request
may have marked it, which is answered **202**, or ended its delete, **204**. If it
cannot be read, the answer stands.

A marked document is in no list, count, search or retrieval, nor are its drafts; an
edit of it answers 404, and the database refuses a write to it. The pass that
finishes case deletes finishes these too, from step 4. A bulk delete does the same
for each document: one the server may still finish is in `deleted_count` and in
`finishing_count`, and once a record is refused, every later document that is not
marked is in `errors`, unchanged.

What this does not cover:

- Until step 5 ends, the conversion routes still show the conversion itself (its
  source file's name and its analysis) to whoever could read it, and a keyed upload's
  receipt replays its answer. The drafts' text is not shown after the mark.
- A vector write still in flight at step 4 can leave chunks. No search serves them,
  and the authored-orphan sweep removes them where it is armed.
- A document deleted while its first ingest runs can be removed by that ingest's
  own clean-up; its record then stays at `requested`.
- During a rolling update, a server of an older version that deletes a document a
  newer one has marked removes the row the old way: no `completed` is written, and
  the discarded draft and its conversion stay.

**`fm-reset-kb`** deletes every document as step 5 does, a marked one included, in
one transaction for all of them, and then removes the vector store's directory. It
sets no mark and writes no `requested`, because the rows go together or not at all.
It writes `completed` for each authored document, with one attempt id for the run
and no account, and none for a shipped runbook. A record that cannot be written
rolls everything back (exit 1). Two things its records do not say:

- `completed` is committed before the directory is removed. A run that stops between
  the two, or exits 3, leaves the vectors until it is run again.
- With `--keep-chroma` the vectors stay, and `counts` says `vector_store_kept: 1`.

What `--all-drafts` deletes beyond that, the conversions and drafts of no deleted
document, has no record. A draft that an older version's reset discarded, its text
kept, stays until `--all-drafts` is passed.

## Work in flight holds a delete off (#2096)

A turn on the case holds the case's **in-flight lease** from before it writes
anything until it has answered. So does every task a turn starts that outlives
it: the turn's commit, its upload links, evidence vectorization and a runbook
draft. So does a title generation (`POST /cases/{case_id}/title`) while it
generates and writes the title (#2580), and so do an edit of the title or
description, a close, and generating, editing, deleting or linking a report
(#3576). Generating a report can take minutes. The lease is shared by every API
replica: a Redis sorted set, `case-inflight:{enterprise_id}:{case_id}`, of one
member per process, renewed every 10 s and lapsing 30 s after its last
renewal.

| Answer | `x-error-code` | `Retry-After` | Meaning | Client action |
|---|---|---|---|---|
| Delete **409** | `CASE_WORK_IN_PROGRESS` | yes | A turn on the case, or work one started, or a title generation, a report being generated or another write above is still running, or another delete or the archiving of the case is. Nothing was cleared. | Retry after `Retry-After`; the work may run longer, so the retry may be refused again. |
| Any write to the case **409** | `CASE_DELETE_IN_PROGRESS` | no | A turn, a title call or a write above: a delete of the case is running. Any write: the case is marked as being deleted (below). No retry succeeds while the mark stands, and what the request had already saved goes with the case. | Reload the case. While it reads `deleting: true`, show it read-only and read it again (from 2 s, at most every 10 s, for at most 60 s) until it is gone (404) or `deleting` clears. |
| Delete **503** | `CASE_DELETE_UNAVAILABLE` | yes | Whether work is in flight could not be read, as Redis is unreachable; or the delete's `requested` record was not confirmed within 30 s. Nothing was cleared. | Retry after `Retry-After`. |

How the two sides avoid a race: the delete first writes a tombstone,
`case-deleting:{enterprise_id}:{case_id}`, and only then reads the lease; a
turn, a title call or a write above first takes the lease, and only then reads
the tombstone.
Each writes before it reads, so they cannot both proceed. Both can refuse at once, which
is safe: nothing runs and nothing is cleared, and a retry decides. The
tombstone is renewed while the delete runs, and the delete removes it when it
is refused or fails. Otherwise (a successful delete, or a removal that failed
or never ran) it lapses 30 s after it was written or last renewed, and holds
the case's turns, title calls and writes above off until then. Archiving will
take the same key, with a value that names it, and is not a delete:
[Case Archiving](../architecture/data-and-storage/case-archiving.md).

While a delete's tombstone stands, `GET /cases/{case_id}` reads `deleting: true`
for every reader of the case (#2510). Unless the case is marked (below), it reads
`false` once the tombstone is removed or lapses. The case answers 404 once a
delete succeeds. No other
read reports it.

Before it answers that 409 or that 503 the delete reads the case again, as another
delete can have marked it or ended meanwhile. If the case is gone it answers 204
instead, and if it is marked, 202. If the case cannot be read, the refusal stands,
unless the case was marked when the delete first read it: then 202.

## The order of a delete (#3566)

1. The creator check, then the tombstone and the lease above.
2. The `requested` record ([where the records are](../development/environment-variables.md#deletion-records)):
   who asked, and the ids of the case's runbook conversions, their drafts and
   source files. If it is not confirmed, the delete answers 503 and clears nothing.
3. Every store is cleared.
4. The mark, `cases.deleting_since`, in a transaction of its own.
5. Every store is cleared again, for a write that landed in between, and the row
   goes, with the `completed` record in its transaction.

| The delete stops | Answer | The case |
|---|---|---|
| before the mark, for another reason | **500** `DELETE_CASE_ERROR` | Stays, not marked. What step 3 had cleared is gone. A `requested` already written stays, and does nothing while the case is not marked. |
| at the mark, when PostgreSQL did not answer its COMMIT | **500** `CASE_DELETE_OUTCOME_UNKNOWN`, no `Retry-After` | Marked or not. Deleting it again is safe. |
| after the mark, for any reason | **202**, no body (a process that died answers nothing) | Marked, and finished by the next pass that can (below); or gone already, when the row's COMMIT landed and was not confirmed. |

A delete of a marked case starts at step 5 and writes no second `requested`; if it
cannot confirm that the delete ended, it answers 202 too. Only a failure to read the case answers 500, and
the pass finishes the case all the same.

**The mark.** It is never taken off. Once it is committed, every write to the
case answers 409 `CASE_DELETE_IN_PROGRESS`, and the database refuses a new write
to it or to its
rows (revision 027's triggers). A report generation stops there, whichever
report type met the refusal. The case cannot be moved to another account
(`fm-reassign-cases` refuses it), so its creator's account cannot be deleted
until the case is gone, and `fm-backfill-case-outcome` passes over it.
`GET /cases/{case_id}` reads `deleting: true`, its other reads answer as before,
no list or search shows it, and it holds up no one's leaving a team.

**Finishing a delete that stopped after its mark.** (For a document see
[above](#the-delete-of-an-authored-document-3566).) A pass lists every subject
with a `requested` record and finishes the ones the database still holds a
marked case for: it clears every store again, then deletes the row, writing the
`completed` record in the
row's transaction. If that record cannot be written, or takes over 30 s, the
row stays. The mark decides, never a record: a case that is not marked, or is of
another enterprise than its record says, is left alone. A marked case whose row
no longer loads is finished like any other. The pass takes the same
tombstone as a delete, so a case with work in flight, or that another delete is
clearing, is left for the next pass. A case that fails is logged by its id and
the error's class, and the pass goes on. The `case_deleted` audit row names no
actor, and counts what the pass itself cleared; the `requested` record says who
asked.

| Where the records are | Who runs the pass |
|---|---|
| The deployment's own database (single tenant) | The API, at startup and every 5 minutes, whatever `RUN_SCHEDULER` says; never under `SKIP_SERVICE_CHECKS` |
| The object store (`TENANT_PROVIDER=multi`) | `fm-finish-deletes`, one pass per run, scheduled by the deployment; it then replays the completed deletes ([below](#after-a-restore-3566)) |

Under `SKIP_SERVICE_CHECKS` no pass runs in the API, so a delete that stops after its
mark waits for a retry, or for a start without that setting.

Run `fm-finish-deletes` with the API's image, settings and database role, plus
`DELETION_RECORDS_LIST_ACCESS_KEY_ID` and
`DELETION_RECORDS_LIST_SECRET_ACCESS_KEY`, which the API does not get. It clears
the stores its own settings name, so they must be the API's. It exits 0 when the
passes ran, cases left for the next one included, and 1 when the records could not
be read or the replay could not write one, when a delete failed, when a store cannot
be used, or when it refused: with the records in the database, under `SKIP_SERVICE_CHECKS`,
without a usable store or a listing key (it names the variable), with settings
that contradict `DEPLOYMENT_MODE` (the API refuses to start with them too), or as
a database role that row-level security does not bind.

## After a restore (#3566)

A backup holds what was deleted after it was taken. Where the records are in the
object store, outside what is restored, `fm-finish-deletes` deletes it again: for
each case and document with a `completed` record that is still kept, it marks the
row, if there is one, and finishes that delete as above, or clears every store when
there is none. For a document it then deletes the drafts and conversions its records
name, as a backup taken before it was published holds its draft and no row of it. A
subject with no `completed` is not touched. Doing it twice does nothing more.

**One bucket and one key pair for each running copy of a deployment.** A `completed`
in the bucket deletes the live row it names, and says nothing of the copy that wrote
it: a delete made in a copy that shares the bucket is replayed on the original. A copy
made to rehearse a restore must not have the live bucket or its keys.

It runs after the finishing pass on every scheduled run, and alone, without that
pass, with `--before-start`: run that before each API start, so that nothing deleted
is served.

Two rules decide how a failure ends:

1. **An answer about one object is that subject's; anything else is the store's.** A
   record that is missing, damaged or cannot be parsed leaves only its own document
   unread. Any other answer from the records' store, none, one that is too slow or
   breaks off, or a record it does not confirm means that the store cannot be used,
   and the pass ends. A record that arrives damaged or breaks off is read once more,
   and that read decides.
2. **"Closed" and "in use" cover all that a record names, not only the row.** A case is
   closed when its row is marked or gone. A document is closed when that holds and no
   draft its records name can still be listed or published. A draft that names another
   document, one that is not marked, is in use, by that document: it stays, with its
   conversion, until that document is deleted or replayed itself.

| | `--before-start` | On the schedule |
|---|---|---|
| Every subject replayed, or a case with work in flight marked and left | 0 | 0 |
| The records' store cannot be used (rule 1), or another store does not answer | **1**, at once | **1**, at once |
| One subject failed twice while every store answers | 0 if it is closed (rule 2), else **1** | **1** at the end |
| One document's record is missing, damaged or cannot be parsed: its row and vectors go, drafts that only that record names may stay | 0 | **1** at the end |

Before a start each call that clears a store has a time limit, 30 s, and one that
takes longer counts as a store that does not answer. Reading the records, all of
them, may take 2 minutes, and composing the stores 3; past either the command exits 1.
It also exits 1, before it reads a record, when the database lacks a table or column
this release declares: migrate it, then run the command again. The LLM traces hold up
no start: they are cleared only for a case whose row came back, and after the first
failure no more are, which the last line counts.

**To start without it,** as when the records' store is down, set
`DELETION_REPLAY_SKIP_UNTIL`, a time with its UTC offset at most 24 hours ahead, and
`DELETION_REPLAY_SKIP_REASON`. Until then `--before-start` prints the reason and
exits 0 before it opens anything, and `GET /admin/config/status` shows both under
`deletion_records`. What a restore brought back is served until a scheduled run
replays it, which the order does not stop. One variable without the other, or a time
that is not valid, makes `--before-start` exit 1; a time that has passed is a
warning, and it runs.

What this does not cover:

- A marked case can be read by its id, by whoever could read it, until the schedule
  ends its delete.
- Replayed answers of a deleted case that cannot be cleared from a restored Redis:
  the caller who holds the same key can read one until it lapses, an hour at most.
- Content published again while the data was back is a new document, which no record
  names.
- Traces made while the data was back stay if the trace store is down at the replay
  before a start and the case's row went.
- A store that answers and refuses to delete does not stop a start when the subject is
  closed. The scheduled run fails.
- Drafts that only a damaged record names stay, and can be listed and published. The
  scheduled run exits 1 for as long as the record is damaged.
- Deletes with no `completed` record: those from before the records, a draft discarded
  on its own, the conversions `fm-reset-kb --all-drafts` deletes.
- A start under the operator's order. And the wait before a start grows with the
  number of records kept: past the 2 minutes for reading them, no start passes
  without that order.
- A single tenant, whose records are in the database that is restored: nothing is
  replayed.

## Erasing a personal tenant (#3569)

**Erasing is not retiring.** `fm-personal-tenant retire` closes a tenant and keeps its
cases, evidence and knowledge. `fm-erase-tenant` deletes all of it, with the person's
account and older personal tenants, and cannot be withdrawn. It needs
`TENANT_PROVIDER=multi`, the store for the deletion records and the identity provider,
and it erases personal tenants only.

```bash
fm-erase-tenant --subject user_01H...                   # what would go; writes nothing
fm-erase-tenant --subject user_01H... --erase personal-3f9c...
```

Run it with the API's own settings and database role. It refuses a tenant with more
than one account, a service account or an operator's, and an account that created a case
in another enterprise. For each tenant, the oldest first, it writes a `requested` record
and marks the tenant in one transaction (`enterprises.deleting_since`, with
`deleted_at`), then revokes the account's tokens. From then on no account gets in or out.
If it says that an erasure was not confirmed, that erasure may still go ahead: run it
again. It exits 1 only when it recorded nothing; 4 means that what is recorded goes
ahead. Keep the person's request until the pass below shows the erasure as ended: each
tenant's line is `erased`, then `gone`.

`fm-finish-deletes` does the rest, about an hour and a half later at the earliest, and
prints how far each tenant came:

1. It closes every personal tenant that has a record, before it does anything else. A
   failed revocation ends that tenant's pass, and stops an API start (`--before-start`).
   A record that names any other enterprise, or spells an id with other capitals, is
   void. That enterprise is left as it is, and its line starts with `refused`. A record
   that names an account by what is no account id ends the pass here, as `failed`. For
   both the run exits 1, and an API start is not stopped.
2. It waits until the mark is an hour old, and until the person's older tenant is gone.
3. It deletes the cases, then the documents, each as its own delete does.
4. It clears the traces by tag, the vectors by stamp, the objects by prefix, and the
   account's sessions, unless the account is now another tenant's. If it found anything, the next pass looks again.
5. It deletes the organization and the user at the identity provider.
6. It deletes the enterprise's row, which takes the rest of the database with it, in the
   transaction that writes the `completed` record.

"Later" in that line needs nothing from you, but for one: *an account no record names*.
A restore brought that account back, and it goes once `fm-erase-tenant --enterprise-id`
has been run again. After a restore a tenant with a record is closed before the API
starts and erased again; once its row is gone, each pass clears its vectors, objects,
sessions, and the invitations that its `completed` record names.
`enterprises_marked_over_a_day`, under `deletion_records` in
`GET /admin/config/status`, is 0 in a healthy deployment.

What stays, and for how long:

- Until it lapses in Redis: replayed answers tied to no case (1 h), case number counters
  (48 h), sign-in state, OAuth codes, rate-limit windows and token watermarks.
- In each process until it ends: the response cache. The trace client's local buffer, on
  the pod that holds it.
- Logs, for as long as your log pipeline keeps them, and backups, for as long as you keep
  them (30 days by design).
- The operator access audit, by design, and the deletion records, which hold ids only.
- After a restore of the database to before the sign-up, with the erasure not ended: the
  person's user and organization at the identity provider, and the invitations elsewhere,
  until you delete them ([by hand](#a-row-gone-before-the-erasure-ended)).
- Chunks in the vector store that carry no tenant stamp and belong to no document's row.

The person may sign up again with the same address and gets an empty tenant. Between
steps 5 and 6 such a sign-up is refused, usually for no longer than one pass.

**A false record.** Whoever holds the API's create-only key for the records can write one,
and one that names a personal tenant erases it. That holder is in the API's process,
which also holds its database credentials. The invitation ids in a record are trusted
too: a false one deletes the invitations whose ids its writer knows, in any enterprise.
A `refused` line, or one about an account id, means that something other than
`fm-erase-tenant` wrote the record: find out what.

### A row gone before the erasure ended

After any restore of the database, read the lines of the next `fm-finish-deletes`. One
that says a tenant's *row was gone before the erasure ended* comes on every run that does
not fail on that tenant, with exit 0: its stores are cleared, and the rest is yours. (A
store that fails gives a `failed` line and exit 1 instead. Two passes at once can also
print it, once; the next run then says `gone`.) The record names no person, and its
account id maps to nothing any more, so work from the person's request:

1. At the identity provider, find the user by the address.
2. Check that no account here has that user's id (`users.sso_provider_id`). If one does,
   the person has come back: stop.
3. Delete the user and their personal organization at the provider.
4. Delete the invitations to that address in every enterprise (`team_invitations`).

## Residuals

- **Traces the backend has not finished with.** The backend deletes
  asynchronously, so a trace can stay visible for a while after the delete
  answers. It also ingests asynchronously, so a trace sent just before the
  search may not be found by it.
- **Traces on another replica (#2573).** After a failed send or connection
  ping the SDK parks traces in a SQLite database on that pod. A parked trace
  replays only when a delete runs on that pod, or at the monitor's next ping
  once the backend is back (`opik_sdk.ping_interval_for`): within the SDK's
  default interval when the backend URL has no path, the form checked live,
  and in effect never under any other form, whose ping would reach the host
  root. A trace parked or
  still batched on another replica is invisible to the delete and can land
  after it. `GET /admin/config/status` reports it under `trace_backend` for
  the worker process that served the request: `server_connection` reads
  `disconnected` while that worker parks, and `parked_messages` counts what it
  holds. Each worker of each replica parks its own traces, so one response
  says nothing about the others.
- **Traces recorded before #2102.** They carry no case tag, so they cannot be
  attributed to a case and a delete does not find them.
- **Tracing turned off later (#2581).** With `OPIK_ENABLED` off or no backend
  URL, a delete does not contact the backend, so traces recorded while tracing
  was on stay there, and the audit row names `llm_traces` under `not_configured`.
- **Document traces recorded before #2575.** They carry no conversion tag, so
  a draft or document delete does not find them.
- **A conversion that left no draft (#2604).** A conversion refused or failed
  before it wrote a draft, or one whose receipt was lost, left no row whose
  delete would purge its traces. Those written since content capture went off
  hold no document text; older ones do, as above.
- **The SDK's own log (#2616 K0).** When the Opik SDK fails to create a span,
  it logs the call's arguments, the prompt among them, at ERROR in the process
  log, and when it fails to finish one, the call's return value, whatever
  capture is set to. Nothing is sent to the trace store, but with
  `OPIK_SENTRY_ENABLE=true` the SDK also reports these log records to Comet's
  Sentry.
- **A runbook quoted into a case.** Knowledge base text that a case's prompt
  carried is that case's trace: the case delete purges it, a document delete
  does not.
- **Draft and document deletes** are subject to the backend's asynchronous
  delete, to other replicas' parked traces (#2573), and to tracing turned off
  later (#2581), as above.
- **Deleted text in ChromaDB's own file.** On a self-hosted install, the text
  of a deleted chunk stays in ChromaDB's database file, in its queue of writes,
  until about 1,000 more writes to that collection. The pages that deleted text
  leaves free in the file are not cleared either.
- **Redis unreachable (ruled 2026-11-04).** The delete fails closed with 503,
  but a turn, a title call or a write that holds the lease as they do, whose
  lease write or tombstone read fails, runs unguarded. It is logged once per
  process and counted on
  `case_unleased_turns_total{reason}` (`no_store`, `store_error`; title calls
  and those writes included). A delete that passes meanwhile can race that work: a turn's
  vectors or upload, or a title call's registry save, can land after the
  delete. A deployment that runs on
  the in-process stand-in for Redis cannot reach this.
- **A stalled holder.** A process that stops renewing for longer than 30 s
  (a frozen event loop, a paused pod) loses its lease, and a delete can then
  proceed under its work.
- **A lost member.** From a member's loss from Redis (an eviction, a failover
  that loses data) until the holder's next successful renewal (every 10 s), a
  delete can pass under running holders. The renewal, or the case's next turn,
  writes the member again.
- **`deleting` is best-effort.** `false` means no delete is *known* to run:
  with no lease store, a failed tombstone read (logged once per process), or
  a tombstone that lapsed under a stalled delete, a read reports `false` while
  a delete may still run. A client still handles a turn's or title call's 409
  `CASE_DELETE_IN_PROGRESS` and the 404 as before.
- **`deleting: true` with no delete running.** On a case that is not marked,
  `deleting` reports the delete's tombstone, which a delete writes before it
  checks for work in
  flight and which lapses 30 s after it was written or last renewed unless it
  is removed. So it can read `true` for up to 30 s with no delete running, and
  turns and title calls are refused for the same span. A client reading again sees it clear.
- **A resume.** Resuming a session on the case
  (`POST /cases/sessions/{session_id}/resume/{case_id}`) is not a turn and
  holds no lease. One that passed its access check before the delete can
  re-write the session pointer.
- **An answer cached for replay after the eraser read the index (#2624).** A
  keyed POST on a case route that holds no lease (reports, close, resume, or
  the create's own answer arriving late) can cache its answer after the
  delete's eraser read the case's replay index. So can a keyed title call:
  it holds the lease while it generates and writes the title (#2580), but
  caches its answer after it releases the lease. Only the same caller
  replaying the same key can read it, for at most 1 h.
- **A lost replay index (#2624).** An eviction under a `volatile-*` policy, or
  a failover, can drop a case's replay index while its entries survive. The
  delete cannot reach them, and the same caller can replay them with the same
  key for up to 1 h.
- **Two in-process caches, stated exclusions.** Their entries outlive a
  delete, on each replica: the LLM response cache, at most 1,000 entries,
  evicted oldest first, and `cached_content_tokens`, at most 4,096, least
  recently used, each until evicted or the process ends. No request asks for a
  deleted case id again, or reads a key back as text, and an eraser would need
  a cross-replica broadcast for memory nothing can read
  ([ruling on #2624](https://github.com/FaultMaven/faultmaven/issues/2624#issuecomment-6719598372)).

## At shutdown

The same record of in-flight work is drained when the process stops: the
container's last release waits up to 10 s for it, cancels what may be
cancelled, and waits for a turn's commit to end, before it closes Redis,
ChromaDB and the database (#2490). See `faultmaven/container/README.md`,
"Ownership and shutdown".
