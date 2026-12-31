---
paths:
  - "faultmaven/modules/auth/**"
  - "faultmaven/modules/case/**"
  - "faultmaven/infrastructure/persistence/**"
  - "faultmaven/cli/**"
  - "faultmaven/modules/agent/domain/services/investigation_service/**"
  - "faultmaven/infrastructure/protection/tenant_turn_cap.py"
  - "faultmaven/config/constants.py"
  - "faultmaven/bootstrap/data_init.py"
  - "faultmaven/api/middleware/tenant_scope.py"
  - "faultmaven/api/middleware/principal.py"
  - "faultmaven/api/routes/**"
  - "alembic/**"
  - "tests/unit/modules/auth/**"
  - "tests/unit/modules/case/**"
  - "tests/unit/cli/**"
  - "tests/integration/modules/**"
---

# Auth, tenancy, sharing and usage accounting

Loaded when auth, case, persistence, CLI or migration code is touched. Table
shapes: `docs/architecture/data-and-storage/schemas/` and the ER diagram;
tables by domain: `docs/reference/database/README.md`. Auth design:
`docs/architecture/security/iam-design.md`.

## Auth modes

| Mode | Algorithm | Use case | Configuration |
|------|-----------|----------|---------------|
| `local` | HS256 (symmetric) | Self-hosted, single-user | `AUTH_MODE=local`, `JWT_SECRET_KEY` |
| `oauth` | RS256 (asymmetric) | Cloud, multi-user, browser extension | `AUTH_MODE=oauth` **and** `OAUTH_ENABLED=true` (startup refuses one without the other; the flag mounts the OAuth router in `main.py`), RSA key pair (`JWT_PRIVATE_KEY_PATH`, `JWT_PUBLIC_KEY_PATH`; `python scripts/generate_oauth_keys.py`) |

Both modes mint the same token shape (`sub`, `username`, `email`, `roles`,
`scopes`, `exp`/`iat`, `iss=faultmaven`, `aud=faultmaven-api`, `jti`, `type`,
`auth_mode`) — see `docs/architecture/security/iam-design.md` §"Unified JWT
Format". Revocation is JTI-based. Expiry (`JWT_ACCESS_TOKEN_EXPIRY_MINUTES`,
default 15, max 1440; `JWT_REFRESH_TOKEN_EXPIRY_DAYS`, default 7, max 90) is a
single source effective in **both** modes; out-of-range values and the retired
`JWT_*_EXPIRE_*` spelling fail at startup
(`docs/architecture/security/jwt-expiry-configuration.md`).

- `OAUTH_REDIRECT_URI_PATTERNS` — where an authorization code may be delivered. Default is the two `identity.launchWebAuthFlow` hosts, `^https://[a-p]{32}\.chromiumapp\.org/?$` (Chrome) and `^https://[a-f0-9]{40}\.extensions\.allizom\.org/?$` (Firefox — a 40-hex digest, **not** the `moz-extension` UUID). The old `chrome-extension://…/callback.html` forms were removed from the default in #1065; a deployment serving pre-#192 extension builds must re-add them. Both patterns wildcard the extension id, so they identify *an* extension, not *ours*.
- `OAUTH_FIRST_PARTY_CLIENTS` + `OAUTH_FIRST_PARTY_REDIRECT_PATTERNS` — which clients skip the consent screen. **Both are required and only the redirect proves anything**: `client_id` is caller-supplied, so the clients list narrows the field but identifies nobody. The redirect list defaults to `[]`, so **nothing skips consent** until a deployment pins its published extension id (#1066). A wrong consent skip fails silently (nothing appears), so `GET /admin/config/status` reports `first_party_consent_skip` to distinguish "never activated" from "working". All three parse as JSON lists; a bare value fails at startup.

## Auth module map

```
modules/auth/
├── contracts.py                    # Public DTOs (UserDTO, AuthTokenDTO, SessionDTO)
├── api/
│   ├── auth.py                     # Login, register, dev-login, token refresh
│   ├── oauth.py                    # OAuth 2.0 flow with PKCE
│   ├── session.py                  # Session management
│   ├── teams.py                    # /teams — list, create, roster, invite, revoke, leave
│   ├── invitations.py              # /invitations — the invitee's half: list, accept, decline
│   └── rate_limiting.py            # Auth-specific rate limiting
├── domain/
│   ├── models/                     # User, Session, RBAC, Organization models
│   └── services/
│       ├── auth_service.py         # Core authentication logic
│       ├── auth_session_service.py # Session management service
│       ├── oauth_service.py        # OAuth 2.0 implementation
│       ├── sso_login_service.py    # Hosted SSO (WorkOS) login path
│       ├── jwt_token_generator.py  # RS256/HS256 token generation
│       ├── user_service.py         # User CRUD operations
│       ├── organization_membership_service.py  # Billing membership
│       ├── service_account_provisioning.py     # fm-provision-service-account
│       └── team_service.py         # Teams: create, the invitation rule, accept, leave
└── infrastructure/
    ├── repositories/               # User, session, OAuth code, team, org repositories
    ├── stores/                     # Redis session stores (FakeRedis for local), token revocation
    └── metrics/                    # OAuth metrics tracking
```

## Case persistence map

```
modules/case/infrastructure/
├── case_repository.py                    # Abstract base repository
├── sqlite_case_repository/               # SQLite implementation (default): repository.py, rows.py, loading.py, saving.py
├── postgresql_hybrid_case_repository/    # PostgreSQL implementation: repository.py (class), rows.py, loading.py, saving.py
├── sessionless_case_repository.py        # Sessionless repository variant
├── case_scope.py                         # Read-scope SQL: the owned ∪ shared-to-my-teams visible-id allowlist (+ driven_only = access=write)
├── case_driver_sql.py                    # The audited case writes, both dialects: the driver (ADR-020) versioned reassign / conditional release, and the hard delete (#1016) row + shares + case_deleted row
├── case_metadata_reader.py               # PostgreSQL-only cross-enterprise operator list (multi): reads the SECURITY DEFINER metadata functions
└── created_bounds.py                     # Creation-date window bounds, normalized to UTC, one place for every repository
infrastructure/persistence/
├── models.py                             # SQLAlchemy ORM models — every table
├── db_errors.py                          # SQLSTATE / driver error out of a SQLAlchemy DBAPIError, one place
└── case_vector_store.py                  # Vector storage for cases
```

The removed `agent_executions` / `agent_tool_calls` tables (#1001) and the
retired case-nested session table (#1935): `docs/reference/database/README.md`
§Tables by domain.

## Tenancy (ADR-017)

ADR-017 supersedes ADR-013's "Organization is the hard-isolation boundary":
three tiers answer three separate questions.

- `enterprises` **isolates** — PostgreSQL RLS keys on `enterprise_id`, denormalized NOT NULL onto every tenant-scoped table (`users.enterprise_id` included) and re-keyed via the `app.current_enterprise_id` session GUC (`app.current_org_id` no longer exists).
- `organizations` **bills** — `organizations.enterprise_id` NOT NULL FK, but `organization_id` on data rows is nullable billing attribution (`ON DELETE SET NULL`) stamped from the actor's organization at write time and never a visibility predicate; org roles (`admin`/`member`/`viewer`) stay the organization's *management* vocabulary and gate no data.
- `teams` **share** — parented by `teams.enterprise_id` (there is no `teams.organization_id`), so one team may span organizations of the same enterprise; membership requires the same enterprise.
- A team **forms by consent** (ADR-017 D4): any account may create one and is its team admin, the admin offers an address a place in `team_invitations`, and the invitee's own accept is the only call that writes a `team_members` row — a pending invitation grants nothing.
- Who may be offered a place is decided **by email domain**, before any account lookup, so the invitation endpoint is not an account-existence oracle: a personal enterprise (`domain IS NULL`) invites nobody, an address off the enterprise's domain is refused, and an address on its own domain whose account is anchored to another enterprise is refused with the *same* status and body.
- An offer to an address with no account is created unresolved and is stamped with the account id by the SSO sign-up path when — and only when — that address lands in the issuing enterprise; expiry is lazy (`TEAM_INVITATION_TTL_DAYS`, default 14; no sweeper) and settled through one reader, so accept/decline/revoke of an elapsed offer all answer **410** and record `expired`, never a withdrawal nobody made.
- ‼ The address key is `strip().lower()` because that is the index `users.email` is looked up by (`func.lower`) — case-folding would miss accounts where the two differ and silently skip the anchored-elsewhere refusal.
- A 404 on this surface carries **no** reason slug (the house `NotFoundError` envelope); only the 403/409/410 family does.
- ‼ Expiry is settled **after** the entitlement check, never inside the shared read — settling first let any account in the enterprise mutate a stranger's invitation and be told 404 for it.
- ‼ `team_service is None` means **single-tenant and nothing else**: it is read deployment-wide as "no team sharing here" (case read allowlist, KB visibility, engine, `GET /teams`), so a missing dependency under multi is fatal at startup rather than `None`.
- ‼ Every write on `ITeamRepository` carries `enterprise_id`, not just the reads.
- Standalone seeds one enterprise (`STANDALONE_ENTERPRISE_ID`, `…0002`) and one default team, and **no organization row** (`STANDALONE_ORG_ID` is deleted from `constants.py`).
- Sign-up (`SSO_JIT_PERSONAL_TENANT_ENABLED`, OFF by default) derives the email domain: a `PERSONAL_EMAIL_DOMAINS` match yields a private enterprise per account; any other domain yields, or joins, that domain's enterprise (`enterprises.domain`) — a sign-up creates NO organization and NO team.
- `sso_org_mappings` maps an IdP organization to an **enterprise** (not an organization); `sso_personal_orgs` is deleted, replaced by `sso_personal_enterprises` (keyed on `(provider, subject)` — a subject handle is unique only within an IdP). Design: `docs/architecture/security/sso-org-mapping.md`.
- Account kinds are exactly `individual` and `service` (`users.account_kind`) — a team is a group of accounts, never an account, and the vocabulary that called one a team is retired. Which integration a service account serves is the separate `users.service_channel` column (e.g. `'slack'`).

**Sharing:** `resource_shares` — polymorphic `(resource_type, resource_id, scope_type, scope_id)` association (ADR-013 §D4, unchanged by ADR-017 — teams still share by consent, just parented by the enterprise now). Single source of truth for team visibility of runbooks/cases/drafts; replaced the nullable `team_id` columns on `cases`/`knowledge_items`/`conversion_jobs`. v1 `scope_type=team`; `organization` reserved (D4a). Retrieval resolves it to a visible-id allowlist in SQL; ChromaDB metadata never carries team state.

**The case driver (ADR-020, #1898).** A case has a **creator** (`cases.user_id`, unchanged) and a **driver** (`cases.driver_id`, nullable FK to `users`, `ON DELETE SET NULL`). NULL means the creator drives; the **effective driver** is `COALESCE(driver_id, user_id)` — `Case.effective_driver_id` in Python, `case_scope_where(..., driven_only=True)` in SQL — and on the wire `CaseSummary`/`CaseDetail.driver_id` is always the effective one, beside `creator_display_name`/`driver_display_name` (display names only, never email). Every reader (creator ∪ shared-to-my-teams) views a case; the driver holds the investigation writes; the creator holds governance. Driving grants NO visibility: no read path keys on `driver_id`.

- ‼ **One resolver, three arms** — `CaseService._may_access` (behind `get_case` and `require_case`): read (no flag); `driver_only=True` = the effective driver AND a reader, so a driver who lost every share is refused even before a release reaches the row; `creator_only=True` = the creator. A falsy `user_id` admits (an internal caller); every route passes the caller.
- ‼ **Refusals say what they refuse (#2806, contract 15.0.0)** — every case route resolves through `CaseService.require_case` (the routes via `resolve_case` in `case/api/routes/dependencies.py`), never `get_case`, whose `None` cannot tell absent from refused. Both raise on a failure to read the case or to decide access, never answering it as absence (#2996). A caller who cannot READ the case → `NotFoundError("Case")` → **404 `x-error-code: CASE_NOT_FOUND`** (absent, deleted and unreadable not told apart; the `NotFoundError` handler labels `resource_type == "Case"`). A reader refused a driver write → `CaseNotDriverError` → **403 `x-error-code: CASE_NOT_DRIVER`**. A 404 for anything INSIDE the case (file, evidence, report, unshared team) is unlabelled, but for the record of a case that is not archived (`CASE_RECORD_NOT_FOUND`): clients close a case on `CASE_NOT_FOUND` alone. A new case route declares `CASE_NOT_FOUND_RESPONSE` (and `CASE_NOT_DRIVER_RESPONSE` for a driver write); `test_case_route_refusal_labels_2806.py` fails on one that does not.
- **Driver** (`driver_only`, a reader refused with **403 `CASE_NOT_DRIVER`**): `PUT /cases/{id}` (and `update_case`, which re-checks the driver on every fresh load of either write path, #2825), `POST /cases/{id}/title` (before any title is generated) and the auto-title (`_auto_title_case_if_default`, `driver_only`), resume (`POST /cases/sessions/{sid}/resume/{case_id}` and `link_session_to_case`), `POST /cases/{id}/reports`, `POST /reports/generate`, report edit/delete/link-case, and `POST /cases/{id}/close` (`close_case`, which re-checks the driver inside its retry).
- **Driver, refused in the service** (the same 403 `CASE_NOT_DRIVER`): the **turn** and **evidence reclassification** (route and in-turn tool), both in `InvestigationService`. The turn resolves through the READ allowlist at the route, and `_verify_access_and_reserve` refuses anyone but the effective driver **after** the `Idempotency-Key` replay (#1888): receipts are keyed on the caller, so a gate ahead of the replay would refuse the retry of a turn the caller committed before the case was reassigned away from them. It runs before the turn cap is charged — and the cap charges the CALLER's billing subject, so the driver pays for the turns they drive. Do not move it to the route. Reclassification admits an assigned driver only with `caller_reads_case` (the PATCH route resolves it through `require_case`) or inside a turn; a caller who does not read the case gets the case's 404.
- **Creator** (governance): `DELETE /cases/{id}` (403 to any other reader, the driver included — 204 would claim a deletion), share and unshare (`share_case_with_team`/`unshare_case_from_team`, 403 to another reader, 404 `CASE_NOT_FOUND` to a non-reader).
- **A case marked as being deleted (#3566)**: `cases.deleting_since` set and committed. The database refuses every write to the case and its rows (revision 027's `deleting_*` triggers, surfaced by `get_db_session` as `CaseBeingDeletedError`, 409 `CASE_DELETE_IN_PROGRESS`), and `require_case(driver_only|creator_only)`, the turn, share and reclassification gates refuse it earlier. Reads of the case stay open; lists, searches and driver releases filter `deleting_since IS NULL`. A new case write path resolves through those gates; a new table of case rows needs the triggers. `docs/guides/database-migrations.md` §"SQLite and PostgreSQL". A case delete sets it (`CaseService.hard_delete_case`): `requested` confirmed, the stores cleared, the mark (`ICaseRepository.mark_deleting`, the only writer), the stores cleared again, then the row with `completed` in its transaction. ‼ Never set a mark without a confirmed `requested`: no pass would find the case. The one other setter, `replay_delete` (`infrastructure/tasks/replay_deletes.py`), acts on a `completed`, after a restore. A failure after the mark is answered 202, never raised: the row is gone already, or a pass ends it. A delete refused by the gate or by an unconfirmed `requested` reads the case again (`require_case`): gone is 204, marked 202. A marked case's stopped delete is finished by `CaseService.finish_delete`, through `infrastructure/tasks/finish_deletes.py`: the API's own task when the records are in the database (not under `SKIP_SERVICE_CHECKS`), `fm-finish-deletes` when they are in the object store. The mark decides, never a record (`infrastructure/deletion_records/`), and the row is never loaded as a case. A store behind a stand-in for a named server that was down at startup fails every delete before anything is cleared (`case_store_erasers`).
- **An archived case (#3576)**: `cases.archived_at` set, by `fm-archive-cases` alone, which nothing schedules yet. The database refuses nothing, the code does: `Case.require_unmarked()` is the one rule for a write, for both marks (the delete's code first), and `prepare_for_save` applies it to every full save. A write that is not a full save (`save_progress`, a targeted UPDATE, a row of another table) must ask it itself, and one that changes what an archive holds without raising the version also holds the case's lease (`case_lease`, `api/v1/dependencies.py`) and asks again under it. Lists and searches filter `archived_at IS NULL`; only `list_all_cases` (the operator's) passes `include_archived=True`. `docs/architecture/data-and-storage/case-archiving.md`.
- **A document marked as being deleted (#3566)**: `knowledge_items.deleting_since`, set by `KnowledgeService.delete_document` for an authored document (`document_deletion.py`: the case delete's records and finisher, but marked before its vectors are cleared; the mark's transaction discards the drafts naming it). Lock order: knowledge items, conversion jobs by id (`lock_conversions`), drafts. Only the trusted `get_by_id`/`get_document` returns it, so that a retry can delete it; every other reader filters `deleting_since IS NULL`, and a new one must. An edit reads it as deleted. `docs/operations/case-deletion.md`
- **A tenant being erased (#3569)**: `enterprises.deleting_since` with `deleted_at`, set only by `mark_erasing` (`infrastructure/tasks/erase_tenants.py`), from `fm-erase-tenant` and the pass that closes a personal tenant with a record; the pass refuses any other enterprise, without waiting for its lock. Its transaction holds the enterprise's row lock and writes no other row but the record: with an account written in it, it deadlocks with an account's move. Nothing clears it. A new writer of `users.enterprise_id` must read it under a share lock (`account_anchor.read_anchor` with a session). A new store keyed by enterprise or account needs an eraser there. `docs/operations/case-deletion.md` §"Erasing a personal tenant".
- **Creator or effective driver**: `PUT /cases/{id}/driver` and `GET /cases/{id}/driver-candidates` (`case_driver.CaseDriverMixin`). A non-reader gets 404; another reader 403; a target who is not a candidate 422; a version race lost three times 409 `CASE_VERSION_CONFLICT`. A TERMINAL case is NOT refused: it still has driver-only writes (text questions, report regeneration and edits). Candidates = the creator (any account kind, but only while ACTIVE) + the ACTIVE INDIVIDUAL members of EVERY team the case is shared with, in its enterprise — the case's audience, including teams the caller is not in (a service account would leave no human able to write the case). The response is `{candidates: [{user_id, display_name}]}`. Standalone has no teams, so the creator is the only candidate and any other target is the same 422 — no special refusal. Naming the creator stores NULL; naming the current driver writes nothing.
- ‼ **Every driver change is versioned and audited in one transaction** — `ICaseRepository.reassign_driver` (compare-and-swap on `version`) / `release_driver` (conditional on the stored driver), both bumping `version` and writing a `user_audit_log` row `event_type=case_driver_changed`, `event_category=authorization`, `details={from_driver_id, to_driver_id, reason}` (effective ids; reasons `reassigned | unshared | left_team | deactivated | reanchored | creator_reassigned`). The bump is what makes a turn in flight fail with 409 `CASE_VERSION_CONFLICT` — a reassignment during a turn is NOT refused; the rare lost turn spend is accepted. ‼ The full-row save NEVER writes `driver_id` (both SQL repositories' UPDATE omits it; the in-memory one keeps the stored value) and neither does the unversioned `update_metadata_fields` channel: its one writer is `reassign_driver`/`release_driver` (plus `fm-reassign-cases`' own UPDATE), so no turn's save can write a driver back. Loads carry it.
- ‼ **Release points (ADR-020 D3): the driver must always be able to read the case.** An operation that would cost the driver their LAST read path hands the case back to its creator FIRST — before its own write, because that write commits in a store the case store cannot share a transaction with: unshare (`release_driver_for_unshare`), leaving a team (`TeamService.leave_team` → the case contract's `ICaseDriverRelease`, which also covers a team retired by its last member), deactivation (`UserService.deactivate_user`, the admin path included), `fm-personal-tenant reanchor` (a step ahead of the anchor move) and `fm-reassign-cases` (clears `driver_id` in the owner swap's own UPDATE: the new creator drives). The ports are bound by the composition root (`bind_case_driver_release`) because both services are built before the case service. **Release-first fails safe, and that is its residual:** if the write then fails or is refused — e.g. a last-admin leave answered 409 — the case went back to its creator needlessly, audited, and can be reassigned. A release ONLY after the write is never allowed. **And a second pass after the write**: unshare (on a fresh load), leave (only when the leave happened) and deactivation run the same conditional, idempotent, audited release again, because a reassignment can land between the first pass and the write. ‼ The case store never blocks a deactivation: a release that raises is logged and counted (`faultmaven_case_driver_release_failed_total{hook}`) and the account is deactivated anyway. Security never depends on these hooks; liveness does.
- `GET /cases?access=write` (and `CaseSearchRequest.access`) lists the cases the caller DRIVES — the extension's list (ADR-020 D8) — ANDed onto the read scope in the same WHERE clause, so `total_count` agrees with the page. `access=read` (default) is every case the caller can read.
- **Known refusal-shape gaps, unchanged by the split** (documented, not fixed): `IdempotencyMiddleware` replays a non-turn POST's committed response before its gate (keyed on the caller, so a former driver replaying their own response learns nothing new); deleting a runbook report answers 403 to the driver; a falsy `user_id` bypasses the resolver.
- `PUT /cases/{id}` validates its body first, by design (#2823, contract 16.0.0): a body carrying an undeclared field (`state` included) answers **422** before the case is read, so ahead of the 404, the 403 and the 409 `CASE_TERMINAL`. An empty body answers 400 `NO_UPDATES` after the gate and the terminal check (an absent case: 404).
- On a **terminal** case, a reader's turn carrying a file, a paste, `status_transition` or `file_reclassification` gets **409 `CASE_TERMINAL`** before the service's 403, because the route's terminal gates deliberately sit after the replay too; it leaks nothing reading the case does not already show.
- ‼ **KB retrieval follows the driver (ADR-020 D9, owner amendment 2026-10-09)**: a case retrieves with its effective driver's knowledge (global ∪ the driver's personal KB ∪ the driver's teams' runbooks), keyed in ONE place — `retrieval_scope.retrieval_principal` behind `case_retrieval_scope`, which push, pull, dedup and the lookup for a user's question about the knowledge base (`kb_question_lookup`) all use, and which the pre-fetch's `kb_context_origin` stamp reuses so the stamp and the fetch always name the same account; the model's answer text is accepted disclosure; stored `sources` are gated per viewer at read time (#1920). The cached pre-fetch (`case.kb_context`) carries `kb_context_origin = {driver_id, query, trigger}`; context fetched for anyone but the current effective driver is hidden from every reader (`kb_push.visible_kb_context` → `kb_context_is_stale`) and is re-run with its stored query at the next turn's start (`KbPrefetcher.refresh_for_driver`), or cleared if it cannot be. Checked at the consumer, so no driver-changing write (reassign, every release, `fm-reassign-cases`, the FK's `SET NULL`) has to know the field exists. Residual, accepted: excerpts already in a prompt stay until the next fetch.
- Actor attribution (ADR-020 D6): evidence `collected_by` and the confirming user of a pending terminal transition (`triggered_by`) record the effective driver (on a turn, the driver IS the principal), and the `/ui` resolution view's `solution_applied.applied_by` is always the effective driver (#3140 S4c-3). The runbook-conversion destination, the title sequence, the active-case limit, the Slack auto-share's `created_by` and the `organization_id` stamp stay with the creator. Slack cases: the workspace's service account creates and drives them, so no human can reassign one; only `fm-reassign-cases` moves it.

## Usage accounting and the turn cap

`turn_usage` is keyed on `(enterprise_id, billing_subject_kind, billing_subject_id, usage_date)` and holds the investigation turns accepted that day. The enterprise leads the key because RLS scopes the table on it: a conflict target that omits it can resolve to a row the inserting session cannot see, and `ON CONFLICT DO UPDATE` then raises rather than counting — which after a same-day re-anchor refused every remaining turn of the UTC day.

It is the ledger the per-tenant turn cap (`TENANT_DAILY_TURN_CAP`, default 30/UTC day) reserves against (ADR-016 D5.3, re-keyed to a billing subject by ADR-017 D5): the **billing subject** is the account's organization when it has one, and the account itself when it does not — "personal" is no longer a flag or a separate table, just the state of having no organization. The reservation is a single `INSERT … ON CONFLICT … DO UPDATE … WHERE turn_count < :cap RETURNING`, so a refused turn increments nothing. Rows are written for every billing subject, capped or not — an organization is never refused, but its counts are what the default is tuned against. The cap itself is `organizations.daily_turn_cap` (NULL = deployment policy, 0 = uncapped, N = N/day; only an organization is writable — an account in no organization has no row to carry an override), written by `fm-set-turn-cap --enterprise-id ... --organization-id ...` (or `--account-id`, read-only) and read on every turn. Charged inside `InvestigationService.process_turn`, after the case load and access check — so a 404/409/422 and a cross-tenant probe cost nothing. Single-tenant deployments are never capped and never touch the ledger.

**Every message pays, asides included** (#1329: the cap bounds compute, not diagnostic progress, and a classifier-keyed exemption would be a free channel). What an out-of-band aside (small talk, trivia, a question about FaultMaven itself) changes is the route, not the charge: it is answered from a small prompt outside the engine, recorded with `TurnOutcome.OUT_OF_BAND`, excluded from every investigative-turn count, and hidden from every history fidelity; the message clock (`current_turn`) still advances, and the investigation turn is what clients should display — `TurnResponse.investigation_turn` on the reply to a submitted turn, `Message.investigation_turn` per conversation row (null on a `system` notice, which owns no turn), and `investigation_turn` on every schema that publishes a turn FOR DISPLAY — the case reads (`CaseUIResponse_*`, `CaseSummary`, `CaseDetail`, `AdminCaseMetadata`), the conversation rows (`Message`), and the evidence and uploaded-file rows (`EvidenceDetailsResponse`, `DerivedEvidenceSummary`, `SourceFileReference`, `UploadedFileMetadata`, `UploadedFileDetailsResponse`, `case_ui.EvidenceSummary`) — #1387/#1391, contract 3.6.0. The `*_at_turn` / `turn_number` / `current_turn` fields keep their meaning as the MESSAGE clock and are what anchors and jump-to-turn are keyed on. The row field is an **ordinal** (the clock at that row minus the asides at or before it), the other two are the case's running **count**; they are one formula (`Case.investigation_turn_at`) read at different points, and they agree on the newest row, which is what keeps a live label and a reloaded one equal. The clock is still what ADDRESSES a turn — conversation anchors, evidence `uploaded_at_turn` — so display the ordinal and address by the clock.

**The LLM usage ledger is a different table with the opposite failure contract** (#640). `llm_usage_daily` (keyed on enterprise, UTC day, billing subject, actor, provider, model, outcome) and `llm_turn_spend` (one row per engine turn, deleted with its case) record the spend of every billed call, in both deployment modes, after the call — and a failed write never fails anything: it is counted on `llm_usage_unpersisted_calls_total{reason}`. The payer comes from the same `billing_subject_for` the cap charges with, plus a third kind, `none`, because metering must not refuse what the cap would. No key column is nullable (`''` for no actor or no subject) and there is no FK on the actor. Do not fold one ledger into the other, and do not expect them to reconcile. Semantics: `docs/operations/monitoring/llm-cost-observability.md` §"The usage ledger".

## Operator entrypoints

Everything an operator runs against a deployment is an `fm-*` console entrypoint
in `faultmaven/cli/` (`[project.scripts]`), shipped with the installed package —
`scripts/` is excluded from the wheel and never COPYed into the image (#887).
Inventory and semantics: `docs/operations/operator-cli.md`.
