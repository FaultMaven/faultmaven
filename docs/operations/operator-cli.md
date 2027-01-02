# Operator console entrypoints (`fm-*`)

Deployment procedures ship *with the installed package*, not as files under
`scripts/` — the wheel excludes `scripts/` and the image never COPYs it, so a
path-based in-pod invocation cannot work (#887). The entrypoints below are
declared in `pyproject.toml` `[project.scripts]`, implemented in
`faultmaven/cli/`, and land on `PATH` wherever FaultMaven is installed (the API
pod; locally after `pip install -e .`).

```bash
# In a pod:
kubectl exec -it deploy/faultmaven-api -- fm-provision-sso-org --name ...
```

Every command but `fm-purge-traces`, which reaches only the trace backend,
acts on the deployment's database, so each refuses to run without a persistent
one (#1659). An empty `DATABASE_URL`, `:memory:`, an
in-memory SQLite URL or a value that does not parse as a database URL makes it
exit 1 before it reads or writes anything. It prints the API's boot refusal on
stderr and nothing on stdout.

| Command | What it does | Detail |
|---------|--------------|--------|
| `fm-promote-platform-admin <username>` | Promote a user to platform admin (deployment operator) | [Account provisioning](./account-provisioning.md) |
| `fm-demote-platform-admin <username>` | Remove platform admin privileges | [Account provisioning](./account-provisioning.md) |
| `fm-provision-service-account -u slack-agent` | Mint a service-account OAuth refresh credential (`AUTH_MODE=oauth`) | [Service account credentials](./security/service-account-credentials.md) |
| `fm-provision-sso-org --name ... --slug ... --domain acme.com --workos-org-id org_...` | Provision a Cloud tenant (enterprise carrying the customer's domain + organization) and its WorkOS org mapping (`TENANT_PROVIDER=multi`). Creates NO team — teams form by consent (ADR-017 D4) | [SSO org provisioning](./sso-org-provisioning.md) |
| `fm-remove-org-member --enterprise-id ... --organization-id ... --user alice --yes` | Remove a BILLING membership AND revoke that user's tokens, as one operation (#874); the account keeps its enterprise anchor — leaving an organization changes what is metered, not what is visible (ADR-017 D5) | [Account provisioning](./account-provisioning.md) |
| `fm-personal-tenant retire --subject user_01H... --apply` | Retire a JIT personal tenant (fence the enterprise, revoke tokens, stamp the binding retired+policy, delete the WorkOS org by recorded id, delete the mapping); the account STAYS anchored (`users.enterprise_id` is NOT NULL, ADR-017 D3); `--next-login refuse\|fresh-tenant`; dry run by default (#1045 D8) | [SSO org provisioning](./sso-org-provisioning.md) §"Retiring a personal tenant" |
| `fm-erase-tenant --subject user_01H...` / `--erase <slug>` | Erase a personal tenant and the person's older ones, with everything in them (#3569). Without `--erase` it prints what would go, and the slug to pass. With it, it records the erasure, closes the tenant and revokes its tokens; `fm-finish-deletes` then deletes. Cannot be withdrawn. Run it with the API's settings and database role, not the owner DSN. Exit 1: refused or an error, nothing recorded; 4: not confirmed, or only in part, and what is recorded goes ahead: run it again | [Case deletion](./case-deletion.md#erasing-a-personal-tenant-3569) |
| `fm-personal-tenant re-anchor --subject user_01H... --enterprise-id ... --apply` | Move a personal account onto a mapped company enterprise (billing organization membership is a separate, deliberate act — ADR-017 D5) | [SSO org provisioning](./sso-org-provisioning.md) §"Re-anchoring a personal account to a company enterprise" |
| `fm-personal-tenant purge-idp-org --provider-org-id org_01H... --apply` | Remove a provider-side organization no tenant claims (explicit id only) | [SSO org provisioning](./sso-org-provisioning.md) §"Cleaning up a provider-side organization" |
| `fm-reassign-cases --enterprise-id ... --from-user slack-agent --to-user slack-T0123 --case-ids-file ids.txt --dry-run` | Move cases to a new owner within one ENTERPRISE, with the team share and an audit row; the new owner must be anchored to that enterprise, and a named case that is being deleted is refused | [Reassigning case ownership](./reassigning-case-ownership.md) |
| `fm-backfill-case-outcome --dry-run` / `--yes` | Compute the case outcome record (`progress.outcome`, #2615) once for every stored case without one, from the case as stored, repair a terminal case's record no terminal write folded, and rewrite a record of an older shape (#2811); writes the progress blob alone (version bumped, `updated_at` kept), retries a lost version race, skips a case with work in flight (exit 3: re-run), passes over a case being deleted; idempotent; `--enterprise-id` required under `TENANT_PROVIDER=multi` (run once per tenant). A case that fails is listed and the run goes on (exit 1, which outranks a skip's exit 3). Run it after the release that writes the record, and after each release that raises its shape, before any release that switches a reader onto it: no reader computes a missing record | [Backfilling the case outcome record](#backfilling-the-case-outcome-record) |
| `fm-set-turn-cap --enterprise-id ... --organization-id ... --show` | Read one billing subject's daily investigation-turn cap and today's usage (or `--account-id`, read-only) | [SSO org provisioning](./sso-org-provisioning.md) §"Changing one tenant's daily turn cap" |
| `fm-set-turn-cap --enterprise-id ... --organization-id ... --cap 200 --yes` | Raise/lower it, or `--unlimited` / `--clear`; effective on that subject's NEXT turn, no restart (ADR-016 D5.3, re-keyed to a billing subject by ADR-017 D5) | same |
| `fm-reset-kb --dry-run` | Wipe/re-bootstrap the KB (refuses under `TENANT_PROVIDER=multi`) | [Data & storage management](./data-storage-management.md) |
| `fm-wipe-deployment` | Inventory every wipe surface (resolved targets, writes nothing) | [Deployment wipe](./deployment-wipe.md) |
| `fm-wipe-deployment --verify` | Positively verify a clean slate; exit 5 on residue (#819) | same |
| `fm-wipe-deployment --wipe --confirm-target faultmaven --yes` | Wipe vectors + object storage + Redis | same |
| `fm-llm-overrides --show` / `--reset KEY... --yes` | List, or remove, the LLM settings stored from the dashboard (cloud), which outrank the environment. The way back when startup refuses a stored value (#3434) | [A stored LLM setting stops startup](#a-stored-llm-setting-stops-startup) |
| `fm-migrate` | Upgrade the database to head (`alembic upgrade head`) through the log chain: a failure is its class and frames on stderr, exit 1, never alembic's `FAILED:` text (#2888). It refuses a non-persistent `DATABASE_URL`, read alone as alembic reads it. The startup migration runs it; `--config` names another `alembic.ini` | [Database migrations](../guides/database-migrations.md) |
| `fm-purge-traces --before <time>` / `--delete --confirm-project <project>` | Count, then delete, the traces and spans that started before a cutoff in the configured trace project: the content written before #2698 (#2700). Exit 3: run it again; 4: the cutoff is too early | [Case deletion](./case-deletion.md#purging-the-traces-written-before-2698) |
| `fm-archive-cases` / `--case <id>` / `--trim` | One run of the archiving of finished cases, in every enterprise (`DEPLOYMENT_MODE=cloud`, #3576). First it removes what an undo of the last 30 days left in storage. It archives nothing before `CASE_ARCHIVING_START_DATE`, or without one, and says how many cases are past their 90 days. At most 300 cases, and none begun after 30 minutes (`--limit`, `--minutes`). Then, in the time that is left, and without a start date too, it checks the archives of the archived cases, and writes a new one where an untrimmed case's is missing or damaged. In between it compares each case archived 60 days ago with its archive, and prints the ids of those it would trim. ‼ Only `--trim` removes live data: that of each such case that is equal to its archive, which is then the only copy, and what the other stores hold of it. With it, a run then clears the trimmed cases whose other stores were never cleared, before it archives, and ends with clearing the others again, for 60 days after the trim and in the time that is left. A case that differs gets a new archive and waits 60 days again. It prints counts, and by id each case that was refused, failed or has no end time, each whose archive was not good, whatever became of it, each that was not trimmed or not cleared for a reason that needs someone, each of which an undo's leftovers were not removed, and the case at which a run ended early, whose counts are of what it had seen until then; a run ended by a signal prints none of it. `--case` takes that case alone, if it is due, archived or undone of late; `--accept-missing-uploads` with it writes its archive also when uploads are not in storage; no option trims a case whose upload was lost after that, or writes a new archive while an upload differs from the one archived, also not of a case whose archive an undo kept: it is refused until the upload is put back. Redis, the database or the file storage ends the run when it fails; a store that only the clearing needs, and that fails once the run has begun, ends the clearing alone, and is named. A vector store that does not answer when the command starts refuses the run, with `Refusing to run: External ChromaDB is required under DEPLOYMENT_MODE=cloud but is unusable`: nothing is done. Where a new archive took the uploads without comparing them, as the old manifest could not be used, it says so at the case. Exit 1: refused, a store failed, or something needs you: also when a new archive had to be written, when one was not checked for 7 days, when a trimmed case that was to be cleared was not for 7 days, and when what an undo left was not removed, also because the case was in use or the time had ended. Nothing schedules it yet | [Case archiving](../architecture/data-and-storage/case-archiving.md#the-job), [its schedule](./evidence-job-scheduling.md#1d-case-archiving-fm-archive-cases-3576) |
| `fm-undo-case-archiving --enterprise-id ... --case ... --dry-run` / `--yes` | Make an archived case a live case again, as long as it is not trimmed (`DEPLOYMENT_MODE=cloud`, #3576): clear the mark, start its 90 days again, and remove the newest archive if the case is equal to it, with an audit row. Older ones stay and are named as not compared. If the case differs, or that archive cannot be read, the case is live again and every archive stays: the command says why and exits 1. It does not look at uploads: put an altered one back first, or, if no archive was kept, the altered file is archived next time. A kept archive goes with the case. Run it with the API's settings and database role. `--dry-run` says when it was archived and can be trimmed, and which of the archives that have a row an undo would remove or keep; what storage holds besides goes too. Exit 0: undone, or there was nothing to undo, and each archive that is kept is named; 1: refused, in use or failed, and nothing was changed unless it says so. When it says that archives may be left, run it again. It does not bring back a driver's release, an unshare or a reassignment made meanwhile | [Case archiving](../architecture/data-and-storage/case-archiving.md#the-undo) |
| `fm-finish-deletes` / `--before-start` | One pass over the deletion records in the object store (`TENANT_PROVIDER=multi`): finish each case and document delete that stopped after its mark, then delete again what a restore brought back (#3566). It closes the tenants being erased before both and erases them after (#3569), and prints one line for each with how far it came; two of them leave work to you, with exit 0: [an account no record names](case-deletion.md#erasing-a-personal-tenant-3569) and [a row gone before the erasure ended](case-deletion.md#a-row-gone-before-the-erasure-ended). For a schedule. `--before-start` closes those tenants and does the second alone, before an API start. Exit 1: refused, not listed, a store cannot be used, a record cannot be written, or a delete or an erasure failed (before a start, only of a subject that is not closed: [the rules](case-deletion.md#after-a-restore-3566)), or, not before a start, a tenant's record names an enterprise that is not a personal tenant, or an account by no account id | [Case deletion](./case-deletion.md#the-order-of-a-delete-3566) |

## A stored LLM setting stops startup

Under cloud the LLM gates judge the environment with the stored overrides
applied. A stored value they refuse (a provider whose key is gone, a model that
cannot call tools), or one the settings refuse outright (a provider name that
does not exist), stops every new pod, and changing the environment does not
help, because the stored value outranks it. The log names the gate's error and
this command. No API pod is up to `exec` into, so run it in a one-off pod with
the API's image and environment:

```bash
fm-llm-overrides --show                              # API keys read "set"
fm-llm-overrides --reset chat_provider --yes
```

`--show` also says whether a start refuses what is stored, and marks a row
under a retired name (such as `primary_provider` or `openai_model`) as applying
to nothing: remove it at leisure. Resetting a role's provider
(`<role>_provider`) removes that role's stored model with it.

`--reset` refuses (exit 1) to break a configuration that works: one that passes
the gates now and would not without those keys, such as a key whose provider is
still selected. Running replicas would load it within seconds. Remove both keys
in one command instead. When the stored configuration is already refused, it
removes what you name and warns if what remains is still refused. Exit 3
means the rows are gone but Redis did not answer: restart the running replicas.

The setting returns to its environment value. The next pod start reads it, and
any replica still running reloads. A running replica never installs a stored
configuration its gates refuse: it keeps serving the one it has, and
`GET /admin/config/status` reports `features.llm_config_reload_applied` false
with the reason. A save from the dashboard cannot store such a value: it
answers 422. One stored before that check, or made bad by a later
environment change, can.

## Backfilling the case outcome record

`progress.outcome` (#2615 stage S1) is written at the end of each decision
cycle and at both terminal transitions, so a case stored before that release
has none until its next turn, and a terminal case never takes one. There is no
legacy read path: nothing computes a record when it meets `None`. So
`fm-backfill-case-outcome` runs once per deployment (once per tenant under
`TENANT_PROVIDER=multi`) after the release that writes the record, and again
after each release that raises the record's shape (`CURRENT_OUTCOME_SHAPE`,
#2811), before the release that first switches a reader onto it. Shape 6
(#3140) ships with its reader, the report: until the backfill runs, the
report of a close that declined a resolution cites no confirming
causal-absence row, logged and counted on
`case_outcome_write_failures_total{at="read"}`; its milestones read as
stored. The report's mitigation line is composed from the record's
`mitigation` (#3140 S4c-2a), not from the stored closure statement. The shape-6 rewrite also re-derives each terminal
record's closure statement from the case. Shape 7 (#3140 S4c-2a) adds the
turns of the changes the user reported carrying out that registered as no fix
(`reported_change_turns`): until the backfill runs, `GET /cases/{case_id}`
publishes a closed case's `outcome.closure.statement` as null. Shape 8
(#3299) adds the problem's last observation: until the backfill runs, a
summary states no status at close, logged and counted the same way. Shape 9
(#3039) adds the turn the user reported carrying out a fix registered later
(`attempts[].reported_in_turn`): until the backfill runs, the closing line
dates such a fix at its registration. Shape 10 (#3382) adds the problem's
trailing run of observations showing it gone (`problem.gone_run_turns`),
derived at every fold. Shape 11 (#3216) adds the cause's grade and its
overclaim (`cause.grade`, `cause.overclaims`) and the accepted mitigations
(`accepted_mitigation_ids`). The release that first reads them (#3216 S6b:
the report, its causal map, the `/ui` response and `executed_actions`) ships
after it, so the backfill runs, complete, before that release: per
enterprise, `fm-backfill-case-outcome --dry-run` reports 0 records to write.
Until then a record without them reports its grade as not recorded and lists
no accepted mitigation as run, logged and counted the same way. A shape-11
record without a grade, which a pod of an older release saved, is rewritten
too.

- It computes each record from the case as stored, a fold over no prior
  (ruled on #2636). A verdict the case overwrote in place before the record
  existed cannot be recovered.
- It also repairs a terminal case whose record no terminal write folded
  (`folded_under` an open state): what a transition leaves when its record
  write raised. The repair folds over that stored record: its final verdicts
  (a FAILED window, `accepted_in_turn`) are carried, and its closure, the open
  case's, which is not final, is read off the closed case.
- It rewrites a record of an older shape (`CaseOutcome.shape`): a field the
  stored record lacks would read as its default. The rewrite folds over the
  stored record and mints no new final verdict: what it held final (each
  FAILED window, each `accepted_in_turn`) is carried and marked so. A first
  record and a repair mint.
- It writes the `progress` blob alone, compare-and-swap on `version`
  (`ICaseRepository.save_progress`). The version is bumped, so a turn that
  loaded the case before the write gets 409 and the user re-sends; `updated_at`
  is kept, so no user's case list re-sorts; no save-time derivation runs (no
  offer lapses). A write that loses the version race is tried again from a
  fresh load: tried up to three times in all. A case being deleted takes no
  write: it is passed over, as one deleted since the list was read is, and
  leaves the exit code alone: exit 0 of a writing run means every other case
  that needs a record has one. An archived case (#3576) is passed over in the
  same way, and counted and listed under "Archived". Once its archiving is
  undone, the next run writes it.
- Each disagreement a written record carries is counted once, after its save,
  on the attempt that saved it, and printed per case under "Disagreements
  counted". The process's `faultmaven_case_outcome_conflicts_total` is never
  scraped, so the API's metric does not move. A `--dry-run` counts nothing
  (#2689).
- It marks no unbound re-check told (#2555): the next verified narrated turn
  names each still-unbound row once, five per line, then marks it.
- It skips a case that needs a record while work on it is in flight: a turn,
  a task one spawned, a title call, or a write to its title, description or reports holds
  the case's lease on some replica (the lease a case delete reads). A case whose lease cannot be read is skipped too. Both
  are listed, the exit status is 3 when no case failed, and a re-run picks
  them up. A case that does not need a record is left alone, and its lease is
  not read. Under standalone the lease store lives in the API's own process,
  which the command cannot see: run it with the API idle.
- It is idempotent. A case needs a record when it has none, or when it is
  terminal and no terminal write folded the record it has; only such a case
  is written, and every other case is left alone, so a run straight after a
  writing run (not `--dry-run`) that exited 0 writes nothing. A run that
  skipped or failed cases leaves them for the next.
- A case whose outcome cannot be computed, or whose write fails three times,
  is counted and listed, and the run goes on. The exit status is 1 when any
  case failed, whether or not others were skipped: a failure outranks a skip.

```bash
fm-backfill-case-outcome --dry-run          # what would be written
fm-backfill-case-outcome --yes              # single-tenant
fm-backfill-case-outcome --enterprise-id <id> --yes   # each tenant under multi
```

Unit tests: `tests/unit/cli/`.
