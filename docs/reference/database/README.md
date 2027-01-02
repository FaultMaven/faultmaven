# Database Reference

## Schema

FaultMaven uses **Alembic** for database migrations. The chain is a baseline plus additive revisions on top of it. The baseline, `001_enterprise_baseline` (ADR-017), creates the schema it was written with, the PostgreSQL RLS policies, the append-only operator triggers, the last-admin constraint trigger, and the seed rows (the Standalone enterprise, the Standalone default team, the RBAC roles and permissions); each later revision adds to it without amending it — `002_llm_usage_ledger` adds `llm_usage_daily` and `llm_turn_spend` with their RLS policies, `003_admin_case_metadata` adds the two PostgreSQL `SECURITY DEFINER` functions behind the cross-enterprise operator case list (`admin_case_metadata_page`, `admin_case_metadata_count`; executable by the runtime role `faultmaven_app`, not `PUBLIC`; no table, and nothing on SQLite), `004_definer_trigger_hardening` gives the baseline's two definer trigger functions `row_security = off` and `pg_temp` last on their `search_path`, and `005_definer_search_path_without_public` re-creates all four `SECURITY DEFINER` functions (the baseline's two trigger guards and 003's two reads) with `search_path = pg_catalog, pg_temp`, `row_security = off` and every relation schema-qualified, keeping their owners, grants, comments and triggers, and revokes `CREATE` on schema `public` from `PUBLIC` where the migrating role can (otherwise it warns; see `docs/guides/database-migrations.md`). `006_kb_conversion_source_storage_ref_null` changes no schema: it sets `uploaded_files.storage_ref` to NULL on every KB conversion-source row (`upload_source = 'conversion_source'`, no `case_id`), so the column holds a storage-backend key or NULL in every row (#836). On PostgreSQL it runs under `row_security = off`, so a role the policy would filter raises rather than clearing a subset, and its `downgrade()` changes nothing. `010_turn_receipts` adds `turn_receipts` with its RLS policy (#1888). `014_admin_case_metadata_driver` drops and re-creates `admin_case_metadata_page` with one more result column, the case's effective driver (`COALESCE(driver_id, user_id)`, #1926), re-stating 005's settings, 003's comment and the `EXECUTE` grants; nothing on SQLite. `024_kb_request_receipts` adds `kb_request_receipts` with its RLS policy (#2433). `025_admin_case_metadata_mitigation_disposed` re-creates `admin_case_metadata_page` as 014 did, with one more boolean, `mitigation_disposed` (whether the mitigation carries a disposition, the stage's fifth input, #2100); nothing on SQLite. `026_scrub_convert_receipt_bodies` changes no schema: it sets every convert receipt's `response` (`kb_request_receipts`, `route = 'convert'`) to its job id only, `{"conversion_id": ...}`, dropping the drafts' text stored before contract 15.3.0 (#2452); run it with no pre-15.3.0 pod serving after it, since a body such a pod writes later is never scrubbed. On PostgreSQL it runs under `row_security = off`, so a role the policy would filter raises rather than scrubbing a subset, and its `downgrade()` changes nothing. `alembic heads` prints the current head; `tests/integration/test_alembic_migrations.py` pins it together with the expected table set. The dialect rule every migration must satisfy (SQLite as well as PostgreSQL) is stated once, in the repository `CLAUDE.md` §Database.

- **Authoritative source**: `alembic/versions/` in the repo root
- **ER diagram**: [docs/architecture/data-and-storage/er-diagram.md](../../architecture/data-and-storage/er-diagram.md) (regenerate via `scripts/generate_er_diagram.py`)
- **Schema specifications**: [docs/architecture/data-and-storage/schemas/](../../architecture/data-and-storage/schemas/)

### Migration commands

```bash
alembic upgrade head          # Apply all migrations
alembic revision --autogenerate -m "description"  # Create new migration
alembic downgrade -1          # Revert last migration
```

### Tables by domain

**User domain:** `users`, `organizations`, `organization_members`, `roles`, `permissions`, `role_permissions`, `teams`, `team_members`, `team_invitations`, `user_audit_log`, `oauth_authorization_codes`, `token_revocations`

**Case domain:** `cases`, `case_messages`, `case_actions`, `case_tags`, `case_entities`, `evidence`, `hypotheses`, `hypothesis_evidence`, `solutions`, `uploaded_files`, `reports`, `case_archives`; the causal graph and evidence needs: `causal_nodes`, `causal_edges`, `causal_node_evidence`, `evidence_needs`, `evidence_need_fulfillment`

Investigation activity is recorded in `case_messages` and `case_actions`. `agent_executions` / `agent_tool_calls` are gone, together with their ORM models and the `ICaseRepository` read/write methods (#1001) — the case read path no longer accepts `include_executions`. The table that sat above them, one row per case-nested session with counters nothing wrote, was retired with its routes in #1935 (revision `017`): per-period grouping lives in `turn_history`, `case_messages` and `turn_receipts`, token spend in `llm_turn_spend` / `llm_usage_daily`.

**Turn receipts (#1888):** `turn_receipts` — one row per committed turn that carried an `Idempotency-Key`: the key, the submitting user, a sha256 fingerprint of the turn's inputs (form fields and each file's content), the turn number it committed at, and the `TurnResponse` as the turn built it, before the per-viewer source gate that every reply from it then passes (#1919, #2824) (`json`, not `jsonb`, on PostgreSQL, so it reads back byte-identical). Written in the turn's one transaction by `ICaseRepository.save(case, reports=..., receipt=...)`, so a receipt exists exactly when its turn committed; a retry with the key is answered from it (`.claude/rules/api-contract.md`, the turns row). Keyed on `(enterprise_id, case_id, author_id, idempotency_key)`, the enterprise first because RLS scopes on it. Lifecycle: deleted with its case (`ON DELETE CASCADE`) and with its enterprise (a wipe is `DROP DATABASE`); no retention job — one small row per keyed turn, living as long as the messages it acknowledges.

**Case archives (#3576):** `case_archives` — one row per finished archive of a case: its id, the sha256 of its manifest, when it was written, when the case's live data was cleared (`trimmed_at`, NULL until then), when the other stores were last cleared of the case (`cleared_at`), and when the archive was last found good (`checked_at`). Once `trimmed_at` is set, triggers refuse the case new rows and new content (`case_trimmed`). A case can have several. Deleted with its case and with its enterprise (`ON DELETE CASCADE`). Beside it, `cases.archived_at` and `cases.archive_undone_at` hold when the case was archived and when an operator last undid that. Added by `030_case_archives`, the last two times and the triggers by `031_trimmed_case`. `fm-archive-cases` writes the row, for a case that it archives in the transaction that sets `archived_at`, and sets `checked_at`. With `--trim` it sets `trimmed_at`, in the transaction that removes the case's rows, and then `cleared_at`. `fm-undo-case-archiving` sets `archive_undone_at`, clears `archived_at` and deletes the rows here that were written since, if the case is equal to its newest archive. Otherwise they stay: a case that is not archived can have rows, and nothing takes an archive that has one but the delete of its case or its enterprise.

**Knowledge domain (case-adjacent):** `knowledge_items`, `conversion_jobs`, `conversion_drafts`, `kb_request_receipts`

**KB request receipts (#2433):** `kb_request_receipts` — one row per `POST /knowledge/documents` or `POST /knowledge/convert` that carried an `Idempotency-Key` and published: the key, the author, the route (`upload` | `convert`), a sha256 fingerprint of the form fields and the file's content, and `response`: an upload's 201 body (`json`, not `jsonb`, on PostgreSQL), a conversion's job id only, never its drafts' text (#2452). Written in the transaction that publishes (an upload's in the `record` that completes its item, a conversion's with its job), so a receipt exists exactly when its request published; a retry with the key is answered from it, a conversion's from its job as it now stands. Keyed on `(enterprise_id, author_id, route, idempotency_key)`, the enterprise first because RLS scopes on it. Its subject is the knowledge item (`upload`) or the conversion job (`convert`), exactly the one its route names (a CHECK), and it is deleted with it (`ON DELETE CASCADE`) and with its enterprise; no retention job.

**Tenancy, sharing and usage:** `enterprises`, `sso_org_mappings`, `sso_personal_enterprises`, `resource_shares`, `turn_usage` — semantics in `.claude/rules/data-model.md` and [sso-org-mapping.md](../../architecture/security/sso-org-mapping.md)

**LLM usage ledger (#640):** `llm_usage_daily` (billed LLM calls per enterprise, UTC day, billing subject, actor, provider, model and outcome) and `llm_turn_spend` (one row per engine turn that made a billed call; deleted with its case) — what each row means, attribution, retention and the fail-open counter: [llm-cost-observability.md](../../operations/monitoring/llm-cost-observability.md#the-usage-ledger)

**Deletion records (#3566):** `deletion_records` — append-only: what one attempt at deleting one subject (a case, a knowledge item) reached, with the ids it covers; unique on subject, attempt and state, and with no foreign key, so a record outlives what it is about. Only a single-tenant deployment writes it, for a case delete and an authored document's, one by `fm-reset-kb` included ([the two stores](../../development/environment-variables.md#deletion-records))

**Operator access (ADR-012 D9):** `operator_access_grants`, `operator_access_audit` — [break-glass-content-access.md](../../architecture/security/break-glass-content-access.md)

**Config domain:** `config_overrides` (dashboard-managed settings, hot-reloaded at runtime — cloud mode only; standalone uses `.env` as the sole source of truth)

This listing is by hand; the ER diagram is generated from the ORM models, so trust the diagram on a disagreement.

Historical pre-Alembic SQL scripts are preserved at `docs/archive/legacy-schema/` for reference only. Do not apply them.

## Engine configuration

The async SQLAlchemy engine setup lives in [`faultmaven/infrastructure/persistence/database.py`](../../../faultmaven/infrastructure/persistence/database.py) and branches on the URL scheme.

- **SQLite (Standalone)**: `NullPool` + a per-connection `connect` event listener that sets six PRAGMAs (3 correctness: `journal_mode=WAL`, `busy_timeout=5000`, `foreign_keys=ON`; 3 performance: `synchronous=NORMAL`, `temp_store=MEMORY`, `cache_size=-64000`). Full table, rationale, and deployment assumptions in [docs/operations/data-storage-management.md → SQLite Database Management → Engine configuration](../../operations/data-storage-management.md#engine-configuration).
- **PostgreSQL (Cloud)**: connection pool with `pool_pre_ping`, env-driven pool sizing (`pool_size`, `max_overflow`, `pool_timeout`, `pool_recycle`). Server-side knobs (`shared_buffers`, `work_mem`, `synchronous_commit`, etc.) live in the PG server config, not the application engine layer.

The SQLite PRAGMAs do **not** run against PostgreSQL — the branch is gated on `is_sqlite(url)`.

### Regression coverage

Engine setup is pinned by tests in [`tests/unit/infrastructure/persistence/test_sqlite_pragmas.py`](../../../tests/unit/infrastructure/persistence/test_sqlite_pragmas.py) — verifies all 6 PRAGMAs apply on every NullPool checkout, since PRAGMAs are per-connection state in SQLite.
