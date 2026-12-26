# Deployment Wipe

**Status:** Procedure complete · **Anchor:** fm#819 (Cloud cutover / multi-tenant flip)
**Scope:** the core-repo half. The authoritative cutover runbook is
`docs/operations/cloud-mode-cutover.md` in `faultmaven-enterprise-infra`, which
sequences this procedure alongside the config flip, the identity provisioning and
the Slack agent swap. **This file is the wipe; that file is the cutover.**

---

## What a wipe is for

Returning a deployment to a clean slate — no cases, no evidence, no users, no
tenants — so it can be provisioned fresh. It is the first step of the Cloud
cutover, where the existing data is test data and the multi-tenant flip is
easier against an empty database than against migrated history.

It is **not** a routine operation and it is not reversible. Take a backup first
if the data has any value.

---

## ⚠️ The baseline was amended in place during the ADR-017 campaign

**A database stamped at `a1e0c17bd001` before the baseline's last in-place
amendment (commit `20815cbdd`, 2026-09-16, #1469) never received that amendment
and must be dropped and re-created, not upgraded.** One stamped at or after it
upgrades normally: `alembic upgrade head` delivers `002_llm_usage_ledger` and
every revision after it.

The chain starts at `001_enterprise_baseline`, and while the ADR-017 campaign
was in flight that baseline was edited **in place** rather than appended to.
That is the campaign's own rule (ADR-017, "No data migration, no compatibility
layer"): the schema is rebuilt clean, no deployment holds data worth keeping,
and this wipe is how the live one gets there. Revisions after the baseline are
ordinary additive migrations (the first is `002_llm_usage_ledger`, #640) that
`alembic upgrade head` delivers normally; the warning here is about the
baseline's in-place amendments only.

The consequence an operator has to know: a database that ran the baseline
*before* an amendment landed carries the revision id `a1e0c17bd001` and will
never receive the change, because Alembic sees itself as up to date. `alembic
upgrade head` is a no-op and reports success. The failure then shows up at
runtime as a missing column or a missing constraint — for the team-consent
amendment, every invitation read raises on `team_invitations.revoked_by`.

**A database stamped at the RETIRED chain** — anything provisioned before the
baseline replaced it — cannot be upgraded either. Its `alembic_version` names a
revision that is no longer in `alembic/versions/`, so `alembic upgrade head`
fails with `Can't locate revision identified by '<id>'`, and so does the app's
startup migration. The database still holds the *old* schema entirely. This is
not hypothetical; it is what a developer machine looks like the first time it
meets this campaign.

So, for a database stamped before `20815cbdd` or at the retired chain, in any
environment that is not being wiped anyway:

```bash
# NOT `alembic upgrade head` — from an `a1e0c17bd001` stamped before 20815cbdd
# it never delivers the amendment and says it worked; from the retired chain it
# cannot locate the revision.
dropdb faultmaven && createdb faultmaven
alembic upgrade head
```

To tell which case you are in before dropping anything:

```bash
psql -d faultmaven -c "SELECT version_num FROM alembic_version;"
# a1e0c17bd001  -> the baseline, but possibly an older amendment of it: it is
#                  at or after 20815cbdd iff the token_revocations table exists,
#                  which that amendment created; then `alembic upgrade head`
# a revision in `alembic history` -> the current chain; `alembic upgrade head`
# anything else -> the retired chain; nothing will migrate it forward
# (no such table) -> never provisioned; `alembic upgrade head` is enough
```

CI is unaffected: it always builds from an empty database. This note retires
when the campaign ends and the baseline is frozen.

---

## The surfaces

A wipe that covers only the database is not a wipe. Six surfaces hold state,
and they fail differently when missed. Every store and what the wipe does to it
is in the [store registry](../architecture/data-and-storage/store-registry.md):

| Surface | Holds | If missed |
|---------|-------|-----------|
| PostgreSQL `faultmaven` | cases, evidence rows, users, orgs, enterprises, `sso_org_mappings` | the obvious one |
| ChromaDB | KB + per-case embeddings | searches return chunks whose SQL rows are gone |
| Object storage (S3/MinIO or `data/evidence/`) | uploaded file bytes | orphaned files, and the storage bill |
| Redis | sessions, revocation watermarks, idempotency, SSO state | a stale session or watermark shadows the new tenant |
| Trace store (Opik), where `OPIK_ENABLED` | model calls' metadata, tagged with their case or conversion and enterprise; the prompts and responses of calls traced before content capture went off (#2616 K0) | the old deployment's case and document text, where traced before then, stays in the trace backend. `fm-wipe-deployment` does not reach it, and no wipe step exists yet (#2616) |
| Slack agent PVC — **two** SQLite stores | `credentials.db`: the agent's OAuth refresh credential. `cases.db` (`CASE_STORE_PATH`): the Slack thread → case-id map | a leftover `credentials.db` shadows the new credential seed and the agent authenticates as a user that no longer exists; a leftover `cases.db` resolves every pre-wipe thread to a case id that is gone |

`fm-wipe-deployment` covers ChromaDB, object storage and Redis, and **verifies
four of the five server-side surfaces**: the database, ChromaDB, object storage and
Redis. The database itself is an operator step (below), and the agent's PVC is
an infra step in the cutover runbook. The trace store it neither wipes nor
verifies (#2616).

⚠️ **`cases.db` is easy to miss and nothing here can catch it.** It holds
cross-database references — case ids living in `faultmaven`, mapped from a store
in a different database on a volume this command never sees — so no surface it
inventories reports on it, and the wipe leaves it behind intact. Delete both
files, not just the credential store.

### ⛔ `faultmaven_slack` is a different database — never drop it

```
faultmaven            ← wipe this one
faultmaven_slack      ← slack_bots, slack_installations, slack_oauth_states
```

`faultmaven_slack` holds the Slack **workspace installations**. Dropping it
uninstalls the bot from every workspace and forces a manual re-install in each
one — it is the integration's identity, not test data. `fm-wipe-deployment`
refuses outright if its `DATABASE_URL` resolves to it.

---

## The tool

```bash
fm-wipe-deployment                    # inventory: resolve and report, writes nothing
fm-wipe-deployment --verify           # positive verification; exit 5 on residue
fm-wipe-deployment --wipe --confirm-target faultmaven --yes
```

Installed with the package (`[project.scripts]`), so it is on `PATH` in the API
pod as well as in a local checkout.

### Pass the owner DSN

Every mode refuses an RLS-scoped database role. Under `TENANT_PROVIDER=multi`
the application role sees only its own tenant's rows, so an inventory taken
through it under-reports and — the dangerous half — **`--verify` would pass on a
database that still holds another tenant's data**. `kubectl exec` inherits the
pod's `DATABASE_URL`, which is the application role by design, so override it:

```bash
kubectl exec -it deploy/faultmaven-api -- \
  env DATABASE_URL='postgresql+asyncpg://faultmaven:...@host/faultmaven' \
  fm-wipe-deployment
```

### Read the `target:` lines before wiping

The inventory prints a resolved target per surface — database name, ChromaDB URL
or persist directories, bucket and prefix, Redis `host:port/db`. This is the
point of the command. The tooling it replaced (`scripts/purge_case_data.py`,
`scripts/wipe_case_data.py`, both deleted) hardcoded `data/faultmaven.db` and
would print a clean success report against a stale local SQLite file while the
PostgreSQL deployment sat untouched. `--wipe` therefore requires
`--confirm-target` to name the resolved database back, exactly.

### Scale the API down first

For a local `PersistentClient` vector store, wiping a directory the running API
holds open is the hazard `fm-reset-kb` documents: the server can keep serving
reads from deleted files, or recreate a partial tree under the one just removed.
For an external ChromaDB there is no corruption risk, but a wipe with the API up
just gets re-populated by live traffic.

```bash
kubectl -n faultmaven scale deploy/faultmaven-api --replicas=0
```

---

## The database: drop and recreate, never DELETE

**Do not `DELETE` or `TRUNCATE` your way to a clean database.** It does not
produce one, and the ways it fails are quiet:

- **The baseline migration seeds `roles` / `permissions` / `role_permissions` with a bare
  `op.bulk_insert`**, and Alembic will not re-run it on an already-stamped
  database. Delete those rows and the SSO login path's membership write fails its
  `role_id` FK — **every SSO login fails closed**, with nothing to restore the
  seed but a hand-written INSERT.
- **The same migration seeds the default `enterprises` row** that the user
  repository still falls back to, **and the standalone `teams` row** beside it
  — a team is now parented by its enterprise (ADR-017 D4), and the standalone
  enterprise's default sharing unit is created with it.
- **`operator_access_grants` and `operator_access_audit` reject DELETE and
  TRUNCATE by trigger**, so a blanket truncate aborts part-way and leaves the
  wipe half-applied.

`fm-wipe-deployment --verify` checks for exactly this: the five seeded tables
must be **non-empty**. An empty `roles` is the signature of a DELETE-based wipe.

### PostgreSQL (Cloud)

```sql
DROP DATABASE faultmaven;
CREATE DATABASE faultmaven OWNER faultmaven;
```

**Then re-grant, before migrating.** RLS grants are per-database and
`DROP DATABASE` destroys them. The cluster-level roles (`faultmaven_app`,
`faultmaven_maintenance`) survive; their privileges on that database do not.
Run both provisioning scripts **before** `alembic upgrade head`, so
`ALTER DEFAULT PRIVILEGES` covers the tables the migrations are about to create:

```bash
scripts/apps/provision-rls-app-role.sh        # in faultmaven-enterprise-infra
scripts/apps/provision-maintenance-role.sh
```

Skip this and the app cannot read its own tables, and the `kb_seed` maintenance
job has no role to run under.

Then run the **migration Job** — `RUN_STARTUP_MIGRATIONS` is false on
Kubernetes, so migrations do not come from app startup.

**Then run `provision-maintenance-role.sh` again**, after the migration:

```bash
scripts/apps/provision-maintenance-role.sh    # a SECOND time, post-migration
```

Its `knowledge_items` grant is `to_regclass`-guarded, so the pre-migration run
skipped it with a `NOTICE` while the table did not exist yet. Miss the second run
and `kb_seed` fails with `permission denied for table knowledge_items` — after
the flip, with users already signing in to an empty knowledge base. Re-running is
safe: the script preserves what is already granted.

### SQLite (Standalone)

The equivalent, with the API stopped:

```bash
./faultmaven.sh stop
rm data/faultmaven.db
alembic upgrade head
```

---

## Ordered procedure

```
 1. Back up if the data matters. This is irreversible.
 2. fm-wipe-deployment                     # inventory — check every target: line
 3. Scale the API down to 0.
 4. fm-wipe-deployment --wipe --confirm-target faultmaven --yes
 5. DROP DATABASE + CREATE DATABASE        (operator, owner DSN)
 6. provision-rls-app-role.sh + provision-maintenance-role.sh   ← BEFORE migrating
 7. Run the migration Job.
 8. provision-maintenance-role.sh AGAIN   ← AFTER migrating; the knowledge_items
    grant is to_regclass-guarded and step 6 skipped it with a NOTICE.
 9. Delete BOTH credentials.db and cases.db from the Slack agent PVC.
    The cleanup pod must run as the agent's uid/gid, not the wipe Job's.
10. fm-wipe-deployment --verify            # ← must pass before provisioning
11. Provision, in this order:
      fm-provision-sso-org --name … --slug … --domain … --workos-org-id org_…   (owner DSN)
      human signs in via WorkOS
      fm-promote-platform-admin <username>     (verify the derived username first)
      fm-provision-service-account -u slack-agent --enterprise-id <enterprise_id>
      python -m faultmaven.jobs.run kb_seed --cross-tenant-maintenance
12. Scale the API back up; redeploy the Slack agent.
```

Step 10 gates step 11 deliberately: provisioning onto a half-wiped database is
how you get an `enterprise_mismatch` tenant that needs manual migration to fix.
Step 8 gates the `kb_seed` in step 11, and it fails late — after the flip.

Step 10's order is unforgiving — see `docs/operations/sso-org-provisioning.md`.
An unmapped IdP org fails closed (`sso_org_unmapped`), so the mapping must
precede the first sign-in.

That is unconditional for a **company** tenant, and it is the only shape a wiped
deployment should be in. There is one narrow exception, off by default:
`SSO_JIT_PERSONAL_TENANT_ENABLED` lets an identity that carries **no** IdP
organization provision a personal tenant on first sign-in (ADR-016 D5, #1045).
An unmapped *organization* is still refused either way — a company is never
provisioned by whoever signs in first.

If that switch is on, `sso_personal_enterprises` is a second untenanted table
this wipe must clear (`fm-wipe-deployment` classifies it beside
`sso_org_mappings`), and the WorkOS organizations those tenants own are **not**
removed by any wipe: they live at the IdP. Remove them there too. A person who is
still a member of one signs in with an organization that no mapping names, and
is refused with `sso_org_unmapped` until it is gone. For a single person,
`fm-personal-tenant purge-idp-org` does it: see "Cleaning up a provider-side
organization" in `sso-org-provisioning.md`.

---

## Verify positively

**A green pod proves nothing.** Both the admin bootstrap and the KB bootstrap
fail non-fatally, and `/health` is mostly stubs — the API will come up happily
on a half-wiped database and only fail later, at the first SSO login.

`fm-wipe-deployment --verify` is the positive check. It exits **5** unless:

- every data table is empty (35 tables — case domain, identity, tenancy,
  operator-governance, config overrides);
- every migration-seeded table is **non-empty** (`roles`, `permissions`,
  `role_permissions`, `enterprises`, `teams`);
- the stamped `alembic_version` matches the migration's head;
- the vector store has no collections;
- object storage has no objects;
- Redis has no keys.

It also exits 5 when a surface could **not be inspected** — including a database
the preflight could not reach, a ChromaDB server that fell back to a local tree,
and a real Redis that was substituted by the in-process stand-in. Silence from a
surface nobody could read is not a clean bill of health, which is the entire
failure mode this procedure was built around.

Tables are reported in three states, not two: counted, **absent** (the migration
Job has not run), and **present but uncountable** (a permissions problem, say).
Those need different operator actions, so they are never collapsed — and the
inventory refuses to say "all empty" about tables it did not read.

`knowledge_items` is reported but never asserted: it is 0 immediately after the
migrations and ~91 after `kb_seed`, and both are correct at their own point in
the sequence. Under `TENANT_PROVIDER=multi` the startup KB bootstrap is skipped,
so the pack comes from the audited `kb_seed` job — not from a restart.

---

## Notes

- **Redis is scoped by default.** `--wipe` deletes keys under FaultMaven's known
  prefixes — `session:` (the per-user case sequence included), `client_index:`,
  `sessions:user:`, `idempotency:`, `idem-inflight:`, `turn-inflight:`,
  `kb-inflight:`, `sso:state:`, `sso:login:`, `oauth:code:`, `oauth:claim:`,
  `password_reset:`, `case-inflight:`, `case-deleting:`, `redaction:registry:`,
  the exact keys `faultmaven:llm_config:version` and
  `redaction:pseudonym_key_fingerprint` (matched by equality, so a key that only
  starts with one is left), the configured token-revocation prefix
  (skipped when blank, since an empty prefix would match every key), and **every**
  protection preset's `<prefix>:rl` / `<prefix>:dedup` (`faultmaven_dev`,
  `faultmaven_prod` *and* `faultmaven_staging`) —
  and *reports* the count of keys under any other prefix rather than silently
  skipping them. `--verify` judges Redis against **the same set the wipe
  deletes**, so the two cannot disagree and a Redis shared with another
  application does not make verification unpassable.

  Both presets are swept regardless of this process's `PROTECTION_PROFILE` or
  `ENVIRONMENT`, because the keys were written by whichever preset was live when
  they were written — and fm#985 item 15 moved the standalone default from
  `faultmaven_dev` to `faultmaven_prod`, so an upgraded box has keys under
  both. That
  need not be the one the command resolves: the wipe runs with the API scaled
  down, so it runs in a one-off pod or a shell rather than the API pod, and
  `ENVIRONMENT` defaults to `development`. Matching only the resolved preset
  reported live `faultmaven_prod:rl:*` keys as being under no known FaultMaven
  prefix during the #819 cutover (fm#1052).
  Use `--redis-all-keys` only if that logical Redis database is FaultMaven's
  alone.

  Each fixed prefix is imported from the module its writer builds its keys
  from, so the list cannot drift from the writers; a new writer that exports no
  constant is still not caught. The protection `:rl`/`:dedup` suffixes stay
  spelled both in the wipe and in the rate limiter and dedup middleware.

  Sweeping the short-lived families while a straggler still runs:

  - `case-inflight:` comes back: a holder renewing its lease rewrites a lease it
    finds gone (`infrastructure/concurrency/inflight.py`, `_CaseLease._renew`),
    and `--verify` then fails. Scale the API to 0 first;
  - `case-deleting:`, `kb-inflight:` and `idem-inflight:` stay gone: their
    renewal re-arms the TTL only while the holder's key is still there
    (`infrastructure/concurrency/owned_claim.py`, `RENEW_IF_HELD`);
  - `turn-inflight:` stays gone: a turn's claim is never renewed
    (`modules/case/api/turn_idempotency.py`, `_claim`);
  - deleting `faultmaven:llm_config:version` under a live replica stops its
    config reloads: it reloads only when the shared counter exceeds the version
    it applied, so it waits until the restarted counter passes that or the
    replica restarts.

  Families no running FaultMaven process writes are not listed, so on a shared
  Redis another application's keys under them are never deleted. Each is left
  and reported under no known prefix, and never fails `--verify`:

  - `auth:user:`, `auth:username:`, `auth:email:`, `auth:user_list` (the Redis
    user store): it is built only without a persistent database, which every
    process refuses at boot (fm#1647);
  - `job:` and `lock:report_generation:case:`: no writer today.

  The [store registry](../architecture/data-and-storage/store-registry.md)
  holds each family's row.
- **FakeRedis has nothing to wipe — but only when it is the intended backend.**
  In a base/standalone install the `redis` package is absent, the keyspace lives
  inside the API process, and a CLI process has its own empty copy; the command
  says so rather than reporting "0 keys deleted". **If a real Redis is configured
  and merely unreachable**, the client factory silently substitutes that same
  stand-in — so the command reports the surface as **NOT INSPECTED** and
  `--verify` returns 5. Reading that as an empty Redis is the trap: the
  configured server still holds every session and revocation watermark.
- **A ChromaDB fallback is refused, not swept.** `HttpClient` raises at
  construction when the server is unreachable, and on standalone the factory then
  falls back to a local `PersistentClient`. In that state `--wipe` **refuses**:
  sweeping the local tree would destroy a store the deployment does not read from
  and report success while the server's collections survive intact.
- **Counts distinguish objects from metadata sidecars.** The filesystem backend
  writes a `<key>.meta` beside every file, so a single count of `list_keys`
  roughly doubles the real figure.
- **The service-account isolation claim is not persisted.** It lives only in
  the token chain and is re-stamped on rotation. Lose the rotated refresh token
  and you must re-run `fm-provision-service-account -o` (`--enterprise-id`) —
  see fm#819.
- **`faultmaven_rehearsal`** is the flip-rehearsal namespace's database. Rehearse
  this whole procedure there, including the drop-and-recreate, before the live
  cutover; drop it at close-out.
