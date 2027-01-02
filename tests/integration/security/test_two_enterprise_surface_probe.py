"""Adversarial probe: walk the API surfaces as two real ENTERPRISES (ADR-017).

The successor to ``test_two_tenant_surface_probe.py``. That module walks every
tenant-scoped surface as two principals and asserts nothing of one is observable
by the other; it does so with the **organization** as the tenant, because that is
what the schema, the binder and the repositories key on today. ADR-017 moves the
isolation key one tier up: *the enterprise isolates, the organization bills, the
team shares.* This module is the same probe re-aimed at the boundary the ADR
declares, and it is written **before** the boundary exists — Phase 0 of the
campaign, red on main on purpose.

Posture, and everything else this inherits unchanged from its predecessor: the
app connects as a **non-superuser, non-owner role** with the deployed
``faultmaven_app`` grants (a superuser bypasses RLS, so a probe run as the
migration role would measure the application filters alone and call it
isolation); the real ``faultmaven.main`` application over a real PostgreSQL with
the migrations applied and a real ChromaDB; every attack paired with a **positive
control** issued by the party who owns the row; marker strings that name whose
data leaked; every response body scanned for the other party's markers *including
refusals*, because a 403 whose detail echoes a case title has already leaked; and
a route inventory **derived from the live OpenAPI document** rather than
remembered, so a route added tomorrow fails this module until someone classifies
it.

The three arms
--------------
Each arm is a distinct world, and the difference between them is the whole point:
they separate what the database enforces from what the application enforces.

``two_enterprises`` (fixture ``world``, param ``two_enterprises``)
    A in enterprise E_A, B in enterprise E_B. **No organizations exist** — beta
    runs without them (campaign brief D3). Each principal has a team of their
    own. Nothing of B's is observable by A on any surface, and vice versa. This
    is the arm PostgreSQL RLS guards, and it is the only arm in which operator
    confinement, break-glass grants and the user-administration surfaces are
    probed: those key on the enterprise, and inside one enterprise there is no
    operator boundary to test (fixture ``wall_world``).

``same_enterprise_no_team`` (fixture ``world``, param ``same_enterprise_no_team``)
    A and B both in enterprise E, no organizations, a team each, **no common
    team**. Same "nothing crosses" battery. This is the arm RLS no longer guards
    — both rows carry E, so every policy admits both — which makes it the proof
    that the **application share layer alone** holds inside one enterprise.
    ``test_a_tenant_admin_reaches_no_admin_route_at_all`` runs here too: it is
    about the platform role, not the wall.

``shared_team`` (fixture ``shared_world``)
    A and B both in enterprise E. Two organizations under E — X ∋ A, Y ∋ B, with
    ``organization_members`` rows and tokens carrying ``organization_id`` X / Y
    as **billing context only**. One team T ∋ {A, B}. A owns a case shared to T
    and a private one; a knowledge item shared to T and a personal one. B sees
    the shared sibling on every read surface and **nothing** of the private one
    on the same call — the shared row is the positive control for the private
    row's absence. This is the row ADR-017 adds to the matrix and that no probe
    could answer before it: *two organizations inside one enterprise, one shared
    team.* Sharing is read visibility, not ownership, so B can neither un-share,
    re-share nor mutate what A shared.

The contract this probe pins
----------------------------
Phases 1–3 build to these; the probe reads the **live catalog** and the **live
app**, never the ORM models.

Schema (Phase 1, one clean Alembic baseline):

1. ``enterprise_id VARCHAR(36) NOT NULL`` with an FK to ``enterprises`` on every
   RLS-enrolled table except ``team_members``, which is keyed by one hop through
   ``teams.enterprise_id``. The target set is :data:`ENTERPRISE_SCOPED_TABLES`,
   and every table with RLS enabled in the catalog must be in it — so a new
   tenant table cannot appear un-keyed.
2. Every policy references ``current_setting('app.current_enterprise_id', true)``
   and none references ``app.current_org_id``. The ``knowledge_items``
   global-write arms compare against ``STANDALONE_ENTERPRISE_ID``
   (``…0002``), never the organization sentinel ``…0001``.
3. ``teams`` has no ``organization_id``; ``organization_id`` on data rows is
   nullable billing attribution; ``users.enterprise_id`` is NOT NULL with an FK
   to ``enterprises`` — every account is anchored to exactly one enterprise
   (D3), and migration 052's widening dies with the personal-*organization*
   path it was written for (brief D6/D9; retirement is re-targeted in Phase 4
   and never leaves an account unanchored);
   ``operator_access_grants.target_enterprise_id`` NOT NULL and
   ``operator_access_audit.target_enterprise_id``, with no
   ``target_organization_id`` on either; ``enterprises.domain`` (nullable,
   unique); ``team_invitations`` exists; ``sso_personal_orgs`` and
   ``organization_turn_usage`` do not; ``turn_usage(enterprise_id NOT NULL,
   billing_subject_kind, billing_subject_id, usage_date, turn_count)`` does, with
   its primary key on the enterprise AND the three subject/date columns (see
   :data:`TURN_USAGE_PRIMARY_KEY` for why the enterprise belongs in it).

Binder and tokens (Phase 2):

4. ``faultmaven.config.tenant_context`` exports ``set_current_enterprise_id``,
   ``get_current_enterprise_id``, ``get_current_tenant_id`` and the contextvar
   ``_current_enterprise_id``; the session GUC is ``app.current_enterprise_id``.
   The organization-keyed names are gone.
5. Access tokens carry an ``enterprise_id`` claim (isolation) and an optional
   ``organization_id`` claim (billing; absent in arms 1 and 3). A token without
   an ``enterprise_id`` claim is refused — there is no derive-from-the-user-row
   fallback (ADR-017, "No data migration"). Tokens here are forged with
   ``tests.utils.sign_claims_for`` and the claim set the live generators emit
   **plus** ``enterprise_id``; ``forge_access_token`` is deliberately not
   extended, because Phase 2 rewrites it and this module must not depend on it.

Repositories (Phase 3): the arm-2 and arm-3 assertions are the gate.

The phase ratchet, and its end
-----------------------------
``world``, ``wall_world`` and ``shared_world`` all call
:func:`_require_enterprise_schema` **first**, before importing a single Phase-2
name, and it ``pytest.fail``s with the catalog's own account of what is missing.
``test_the_schema_carries_the_enterprise_key`` makes the identical assertion as a
test, so the reason for a red run is a FAIL row rather than only a fixture error.

Every test here once carried a **strict** xfail (``phase3_pending``), which is
what forced each landing phase to unmark exactly the tests it turned green rather
than leaving a mute button behind. **Every marker is now gone**: the schema test's
went with Phase 1, and the world-backed ones went with Phase 2, which is the
phase that made them pass. Nothing in this module is xfailed, xpassed or skipped
any more — which matters because CI's ``-m postgres`` gate greps for ``skipped``
and ``needs: test-postgres`` blocks every other PR.

Two tests were always unmarked, because they passed even on main:
``test_every_tenant_scoped_route_is_in_the_inventory`` and
``test_the_inventory_states_a_reason_for_every_unprobed_surface``. They read the
OpenAPI document and :data:`SURFACE_INVENTORY` and nothing else, and the
inventory is carried over from the predecessor entry for entry — so when Phase 1
deleted that module, no coverage decision was lost with it.

Shown to fail against a broken boundary
---------------------------------------
Filled in on the revision that turned these green (Phase 2). Each guard the
paragraph above names was broken on a working tree, the whole module was run, the
red rows were recorded, and the file was restored **by content** (byte-for-byte
against a pre-mutation copy, verified with ``git diff``), one mutation at a time.

Two rows are negative results and are kept rather than replaced with a mutation
that would have gone red. They say something this module could not otherwise
state: the per-query tenant terms in the SQL are **defence in depth behind RLS,
not the boundary**, and this probe — which deliberately connects as the limited
``faultmaven_app`` role — cannot distinguish them from the policy underneath. A
green run therefore does not attest to those two lines; the RLS suite
(``tests/integration/test_rls_tenant_isolation.py``) is what does.

==================================================  ============================
Mutation (reverted by content afterwards)           Went red
==================================================  ============================
``CaseService._resolve_shared_case_ids`` passes a   4: the whole arm-2 battery —
foreign enterprise to the share lookup (the         case list, detail/ui/
enterprise arm of the case read filter)             transcript, search, team
                                                    filter. The SHARED case
                                                    vanishes, so every control
                                                    fails: the arm is what makes
                                                    a share visible at all.
``IShareRepository.list_resource_ids`` drops        **nothing** — RLS on
``ResourceShareModel.enterprise_id ==               ``resource_shares`` already
enterprise_id`` (the share allowlist's              scopes the read to the bound
enterprise match)                                   enterprise, and in arms 2
                                                    and 3 both parties share
                                                    one. Defence in depth, and
                                                    unobservable from here.
``IShareRepository.list_resource_ids`` drops        1:
``scope_id.in_(scope_ids)`` (the same allowlist's   ``test_semantic_kb_retrieval
team match)                                         _does_not_reach_the_other_
                                                    party[same_enterprise_no_
                                                    team]`` — A's allowlist
                                                    swallows B's team-shared
                                                    runbook, which is precisely
                                                    the arm #1168 says the
                                                    vector layer takes on trust.
``_inventory_visibility_clause`` drops              **nothing** — same reason as
``KnowledgeItemModel.enterprise_id ==               the share row above.
enterprise_id`` (the KB inventory clause's
tenant term)
``_inventory_visibility_clause`` drops its          5: the KB inventory, by-id
owner/share arms and admits every item in the       read and full-text search in
bound enterprise (the same clause's                 arm 3, and both KB tests in
consent term)                                       arm 2. The clause, not the
                                                    tenant, is what keeps a
                                                    colleague's runbook out.
``OperatorUserScope.admits`` returns ``True`` and   3:
``member_ids`` returns ``None`` (the enterprise     ``..._cannot_read_another_
confinement)                                        enterprises_user``,
                                                    ``..._cannot_mutate_...``,
                                                    ``neither_user_listing_
                                                    names_or_counts_...``.
``bind_request_enterprise_context`` falls back to   2: ``test_a_token_without_an_
``users.enterprise_id`` when the claim is absent    enterprise_claim_is_refused``
(the binder's refusal of a claim-less token)        in both arms — the fallback
                                                    ADR-017 forbids by name.
``InvestigationService._verify_access_and_reserve`` 1: ``test_a_teammates_turn_
drops its ``effective_driver_id != user_id``        is_refused_by_the_service_
refusal (the turn's driver check, ADR-020 D2)       and_costs_nothing``. The
                                                    teammate's turn runs into the
                                                    engine instead of a 403.
The resume route's case lookup drops                1: ``test_a_teammate_cannot_
``driver_only=True`` (ADR-020 D2)                   resume_the_owners_case_in_a_
                                                    session`` — still a 404, but
                                                    from the service's gate, not
                                                    the route's, which is why the
                                                    test pins the ``detail``.
``link_session_to_case`` drops ``driver_only``      **nothing** here: the route's
(the resume's service-side gate, ADR-020 D2)        gate refuses first. Pinned
                                                    by ``TestTheLinkGatesTheCase
                                                    ::test_a_teammate_holding_a_
                                                    share_is_refused`` (unit).
                                                    Both dropped together: the
                                                    teammate's resume is a 200.
``POST /cases/{id}/title`` drops ``driver_only``    1: ``..._cannot_name_the_
(ADR-020 D2)                                        owners_case_or_spend_a_model_
                                                    call``. A model call, then a
                                                    500 from ``update_case``.
``PUT /cases/{id}`` drops ``driver_only``           1: ``..._put_is_refused_as_an_
                                                    absent_case_even_when_
                                                    terminal`` — 409
                                                    CASE_TERMINAL, not 404.
==================================================  ============================
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import uuid
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
from tests.integration.security.conftest import (
    create_limited_role,
    drop_limited_role,
    limited_url,
)
from tests.utils import in_memory_session_service

pytestmark = [
    pytest.mark.integration,
    pytest.mark.security,
    pytest.mark.postgres,
    pytest.mark.skipif(
        not os.environ.get("DATABASE_URL", "").startswith("postgresql"),
        reason="PostgreSQL-only; set DATABASE_URL to a PG instance to run.",
    ),
]

# =============================================================================
# The contract, as constants the schema check reads
# =============================================================================

#: Every table that must carry the enterprise key once Phase 1 lands.
#:
#: Derived, not invented: it is the RLS-enrolled set on main today (29 tables)
#: with ``organization_turn_usage`` replaced by ``turn_usage`` — the turn ledger
#: re-keyed on a billing subject (ADR-017 D5, "what the inventory settled"). It
#: is pinned here AND cross-checked against the catalog's own RLS enrolment
#: below, so a new tenant table cannot appear without an enterprise key.
#: ``team_invitations`` joins it because Phase 1 introduces it as tenant data
#: (D4's consent record): who was invited into which team is exactly the sort of
#: row the wall exists to keep on one side of it.
#: ``llm_usage_daily`` and ``llm_turn_spend`` join it with revision 002 (#640):
#: the LLM usage ledger is per-enterprise spend, enrolled by its own revision.
#: ``turn_receipts`` joins it with revision 010 (#1888): a committed turn's
#: request identity and the response its author was sent.
#: ``kb_request_receipts`` joins it with revision 024 (#2433): the same for a
#: published KB upload or conversion.
#: ``deletion_records`` joins it with revision 027 (#3566): what a delete of a
#: case or knowledge item reached, with the ids it covered.
#: ``case_archives`` joins it with revision 030 (#3576): a case's finished
#: archives.
ENTERPRISE_SCOPED_TABLES = frozenset(
    {
        "case_actions",
        "case_archives",
        "case_entities",
        "case_messages",
        "case_tags",
        "cases",
        "causal_edges",
        "causal_node_evidence",
        "causal_nodes",
        "conversion_drafts",
        "conversion_jobs",
        "deletion_records",
        "evidence",
        "evidence_need_fulfillment",
        "evidence_needs",
        "hypotheses",
        "hypothesis_evidence",
        "kb_request_receipts",
        "knowledge_items",
        "llm_turn_spend",
        "llm_usage_daily",
        "organization_members",
        "organizations",
        "reports",
        "resource_shares",
        "solutions",
        "team_invitations",
        "team_members",
        "teams",
        "turn_receipts",
        "turn_usage",
        "uploaded_files",
        "user_audit_log",
    }
)

#: Keyed without a foreign key: a deletion record outlives the enterprise it
#: names (#3566).
ENTERPRISE_KEY_WITHOUT_FK = "deletion_records"

#: The one table that carries no ``enterprise_id`` column of its own. Its policy
#: reaches the key by a single hop through ``teams.enterprise_id`` (ADR-017's
#: rule for the membership row), so "keyed" for it means the hop's target
#: exists and the policy body performs the hop.
ENTERPRISE_KEY_BY_HOP = "team_members"

#: Tables whose ``organization_id``, where it survives at all, becomes nullable
#: billing attribution (brief D2). ``organizations`` (the column is its primary
#: key) and ``organization_members`` (the billing roster's whole subject) are
#: excluded; ``teams`` is excluded because it loses the column outright.
NULLABLE_BILLING_ORG_TABLES = frozenset(
    ENTERPRISE_SCOPED_TABLES - {"organizations", "organization_members", "teams"}
)

#: The session GUC every policy must read, and the one none may.
TENANT_GUC = "app.current_enterprise_id"
RETIRED_GUC = "app.current_org_id"

#: The RETIRED organization sentinel. ``knowledge_items``' global-write arms
#: compare the bound tenant against a sentinel; under ADR-017 that comparison
#: moves to ``STANDALONE_ENTERPRISE_ID`` and this value must appear in no policy
#: body.
#:
#: Spelled out rather than imported from ``config.constants``, which is where it
#: was read from until Phase 2 DELETED ``STANDALONE_ORG_ID`` outright (the owner
#: rule: retired mechanisms are deleted, not deprecated). A literal is the only
#: way left to name a value that no longer exists in the code, and the thing this
#: constant has to survive — a policy body still comparing against the old
#: sentinel — is a fact about a database, not about a Python name. If a future
#: baseline reintroduces the value under another name, the catalog check below
#: still reads the body and still fails on this string.
RETIRED_ORG_SENTINEL = "00000000-0000-0000-0000-000000000001"

#: Deleted, not deprecated (owner rule, 2026-09-06).
RETIRED_TABLES = ("organization_turn_usage", "sso_personal_orgs")

#: Introduced by the Phase-1 baseline. ``team_invitations`` is NOT here: it
#: carries tenant data (who was invited into which team) and therefore belongs
#: to :data:`ENTERPRISE_SCOPED_TABLES`, which already demands that it exist, be
#: keyed and be enrolled in RLS. Listing it in both would report its absence
#: twice and, worse, would let a Phase-1 baseline that created it *unkeyed*
#: satisfy this list.
REQUIRED_TABLES = ("turn_usage",)

#: The turn ledger's new subject key (ADR-017 D5): the organization when the
#: account has one, the account itself otherwise.
TURN_USAGE_COLUMNS = (
    "enterprise_id",
    "billing_subject_kind",
    "billing_subject_id",
    "usage_date",
    "turn_count",
)

#: **Contract change, made by the architect during the fm#1353 review round.**
#: This module was written expecting the key to be the three subject/date columns
#: and ``enterprise_id`` to be an RLS column only. That is wrong, and the review
#: is where it was found: RLS scopes ``turn_usage`` on ``enterprise_id``, so a
#: conflict target that omits it can resolve to a row the inserting session
#: cannot see. ``ON CONFLICT DO UPDATE`` cannot update a hidden row, and
#: PostgreSQL raises rather than inserting a duplicate — so after an ordinary
#: same-day re-anchor (``fm-personal-tenant re-anchor``) every remaining turn of
#: the UTC day is refused with ``TenantTurnCapUnavailable``.
#:
#: The ledger is per enterprise, per subject, per day, and the key now says so.
#: Proven by
#: ``tests/integration/security/test_tenant_turn_cap.py::
#: test_a_same_day_re_anchor_does_not_break_the_rest_of_the_day``.
TURN_USAGE_PRIMARY_KEY = frozenset(
    {"enterprise_id", "billing_subject_kind", "billing_subject_id", "usage_date"}
)


# =============================================================================
# The schema check — the live catalog's own account of what is missing
# =============================================================================
#
# Read from ``information_schema`` / ``pg_catalog``, never from the ORM models.
# The models are the application's belief about the schema; a probe that trusted
# them would pass against a database no migration had reached.

_ENTERPRISE_ID_COLUMN = "enterprise_id"
_ENTERPRISE_ID_LENGTH = 36

#: Computed once per database url. The schema cannot change inside one pytest
#: session — nothing here runs a migration — and the check is consulted by every
#: world fixture, i.e. roughly a hundred times per run. Caching the *facts*
#: changes no verdict: the failure is raised from the cached facts every time.
_SCHEMA_GAPS: dict[str, tuple[str, ...]] = {}


async def _catalog(conn) -> SimpleNamespace:
    """Everything the contract asks about, in one pass over the catalog."""
    tables = set(
        (
            await conn.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
                )
            )
        ).scalars()
    )
    columns = {
        (table, column): (data_type, length, nullable == "YES")
        for table, column, data_type, length, nullable in (
            await conn.execute(
                text(
                    "SELECT table_name, column_name, data_type, "
                    "character_maximum_length, is_nullable "
                    "FROM information_schema.columns WHERE table_schema = 'public'"
                )
            )
        ).all()
    }
    # A constraint name is unique per TABLE, not per schema, so the joins are
    # qualified by ``table_name`` as well as by schema. Without that, two tables
    # that both name their FK ``fk_enterprise`` cross-credit each other and a
    # table with no FK at all is reported as having one — the check would then
    # pass on exactly the schema it exists to reject.
    enterprise_fks = {
        (table, column)
        for table, column in (
            await conn.execute(
                text(
                    "SELECT tc.table_name, kcu.column_name "
                    "FROM information_schema.table_constraints tc "
                    "JOIN information_schema.key_column_usage kcu "
                    "  ON kcu.constraint_name = tc.constraint_name "
                    " AND kcu.constraint_schema = tc.constraint_schema "
                    " AND kcu.table_name = tc.table_name "
                    "JOIN information_schema.constraint_column_usage ccu "
                    "  ON ccu.constraint_name = tc.constraint_name "
                    " AND ccu.constraint_schema = tc.constraint_schema "
                    "WHERE tc.constraint_type = 'FOREIGN KEY' "
                    "  AND tc.table_schema = 'public' "
                    "  AND ccu.table_schema = 'public' "
                    "  AND ccu.table_name = 'enterprises'"
                )
            )
        ).all()
    }
    rls_tables = set(
        (
            await conn.execute(
                text(
                    "SELECT c.relname FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relrowsecurity"
                )
            )
        ).scalars()
    )
    # ``cmd`` is carried alongside the body because the body cannot be asked
    # which command it guards: ``qual`` and ``with_check`` are boolean
    # expressions, so a filter looking for the word "INSERT" in them matches
    # nothing and silently admits the read policy to a write-arm verdict.
    # ``pg_policies.cmd`` reports one of SELECT | INSERT | UPDATE | DELETE | ALL.
    policies = [
        (table, name, cmd, f"{qual or ''} {check or ''}")
        for table, name, cmd, qual, check in (
            await conn.execute(
                text(
                    "SELECT tablename, policyname, cmd, qual, with_check "
                    "FROM pg_policies WHERE schemaname = 'public' "
                    "ORDER BY tablename, policyname"
                )
            )
        ).all()
    ]
    turn_usage_pk = set(
        (
            await conn.execute(
                text(
                    "SELECT a.attname FROM pg_index i "
                    "JOIN pg_attribute a ON a.attrelid = i.indrelid "
                    " AND a.attnum = ANY(i.indkey) "
                    "WHERE i.indrelid = to_regclass('public.turn_usage') "
                    "  AND i.indisprimary"
                )
            )
        ).scalars()
    )
    domain_unique = bool(
        (
            await conn.execute(
                text(
                    "SELECT 1 FROM pg_index i "
                    "JOIN pg_attribute a ON a.attrelid = i.indrelid "
                    " AND a.attnum = ANY(i.indkey) "
                    "WHERE i.indrelid = to_regclass('public.enterprises') "
                    "  AND i.indisunique AND a.attname = 'domain'"
                )
            )
        ).first()
    )
    return SimpleNamespace(
        tables=tables,
        columns=columns,
        enterprise_fks=enterprise_fks,
        rls_tables=rls_tables,
        policies=policies,
        turn_usage_pk=turn_usage_pk,
        domain_unique=domain_unique,
    )


def _enterprise_key_gaps(cat) -> list[str]:
    """One verdict per table in :data:`ENTERPRISE_SCOPED_TABLES`."""
    gaps: list[str] = []
    for table in sorted(ENTERPRISE_SCOPED_TABLES):
        if table == ENTERPRISE_KEY_BY_HOP:
            # No column of its own: the key arrives through ``teams``. If that
            # hop's target is missing, the membership row is unkeyed too.
            spec = cat.columns.get(("teams", _ENTERPRISE_ID_COLUMN))
            if spec is None:
                gaps.append(
                    f"{table}: keyed by one hop through teams.enterprise_id, "
                    "which does not exist"
                )
            elif spec[2]:
                gaps.append(f"{table}: the hop target teams.enterprise_id is nullable")
            continue
        if table not in cat.tables:
            gaps.append(f"{table}: the table does not exist")
            continue
        spec = cat.columns.get((table, _ENTERPRISE_ID_COLUMN))
        if spec is None:
            gaps.append(f"{table}: no enterprise_id column")
            continue
        data_type, length, nullable = spec
        problems = []
        if data_type != "character varying" or length != _ENTERPRISE_ID_LENGTH:
            problems.append(f"is {data_type}({length}), not varchar(36)")
        if nullable:
            problems.append("is nullable")
        keyed = (table, _ENTERPRISE_ID_COLUMN) in cat.enterprise_fks
        if not keyed and table != ENTERPRISE_KEY_WITHOUT_FK:
            problems.append("has no FK to enterprises")
        if problems:
            gaps.append(f"{table}.enterprise_id: " + ", ".join(problems))
    return gaps


def _policy_gaps(cat) -> tuple[list[str], list[str], list[str]]:
    """(still org-keyed, not enterprise-keyed, sentinel/hop defects)."""
    org_keyed = [
        f"{table}.{name}"
        for table, name, _cmd, body in cat.policies
        if RETIRED_GUC in body
    ]
    not_enterprise_keyed = [
        f"{table}.{name}"
        for table, name, _cmd, body in cat.policies
        if TENANT_GUC not in body
    ]
    defects: list[str] = []
    for table, name, _cmd, body in cat.policies:
        if RETIRED_ORG_SENTINEL in body:
            defects.append(
                f"{table}.{name}: compares the bound tenant against the "
                f"ORGANIZATION sentinel {RETIRED_ORG_SENTINEL}; ADR-017 keys "
                f"the global-write arm on STANDALONE_ENTERPRISE_ID "
                f"({STANDALONE_ENTERPRISE_ID})"
            )
        # The literal ``teams.enterprise_id``, not "teams" and "enterprise_id"
        # separately: the GUC is itself named ``app.current_enterprise_id``, so
        # the looser spelling was satisfied by any policy that read the GUC and
        # mentioned teams — which the org-keyed policy on main already does.
        if table == ENTERPRISE_KEY_BY_HOP and "teams.enterprise_id" not in body:
            defects.append(f"{table}.{name}: does not hop through teams.enterprise_id")
    # The WRITE arms only. Migration 033 split ``knowledge_items`` into four
    # per-command policies, and the read arm grants every tenant the global tier
    # unconditionally — so a sentinel named only there would satisfy nothing
    # about who may WRITE a global row, which is the invariant fm#850 protects.
    # Selected by ``cmd`` rather than by looking for a command keyword in the
    # body, because the body never contains one.
    knowledge_write_arms = [
        body
        for table, _name, cmd, body in cat.policies
        if table == "knowledge_items" and cmd != "SELECT"
    ]
    if knowledge_write_arms and not any(
        STANDALONE_ENTERPRISE_ID in body for body in knowledge_write_arms
    ):
        defects.append(
            "knowledge_items: no policy names STANDALONE_ENTERPRISE_ID "
            f"({STANDALONE_ENTERPRISE_ID}), so the global-write arm is not "
            "keyed on the standalone enterprise"
        )
    return org_keyed, not_enterprise_keyed, defects


def _structural_gaps(cat) -> list[str]:
    """Item 3 of the contract: what must exist, what must be gone, what shape."""
    gaps: list[str] = []

    if ("teams", "organization_id") in cat.columns:
        gaps.append(
            "teams.organization_id is still present; a team is parented by its "
            "enterprise and may span organizations (ADR-017 D4)"
        )
    still_not_null = sorted(
        table
        for table in NULLABLE_BILLING_ORG_TABLES
        if (table, "organization_id") in cat.columns
        and not cat.columns[(table, "organization_id")][2]
    )
    for table in still_not_null:
        gaps.append(
            f"{table}.organization_id is NOT NULL; billing attribution is "
            "nullable because an account may be in no organization (D2/D5)"
        )

    for table in RETIRED_TABLES:
        if table in cat.tables:
            gaps.append(f"{table} still exists; ADR-017 deletes it")
    for table in REQUIRED_TABLES:
        if table not in cat.tables:
            gaps.append(f"{table} does not exist")

    for table in ("operator_access_grants", "operator_access_audit"):
        if (table, "target_organization_id") in cat.columns:
            gaps.append(
                f"{table}.target_organization_id is still present; operator "
                "confinement and break-glass key on the enterprise (D2/ADR-012)"
            )
        spec = cat.columns.get((table, "target_enterprise_id"))
        if spec is None:
            gaps.append(f"{table}.target_enterprise_id does not exist")
        elif table == "operator_access_grants" and spec[2]:
            gaps.append(
                "operator_access_grants.target_enterprise_id is nullable; a "
                "grant with no enterprise is a grant over everything"
            )

    users_enterprise = cat.columns.get(("users", "enterprise_id"))
    if users_enterprise is None:
        gaps.append("users.enterprise_id does not exist")
    else:
        if users_enterprise[2]:
            gaps.append(
                "users.enterprise_id is nullable; every account is anchored to "
                "exactly one enterprise (ADR-017 D3); migration 052's widening "
                "dies with the personal-organization path"
            )
        if ("users", "enterprise_id") not in cat.enterprise_fks:
            gaps.append("users.enterprise_id has no FK to enterprises")

    domain = cat.columns.get(("enterprises", "domain"))
    if domain is None:
        gaps.append(
            "enterprises.domain does not exist; sign-up derives the enterprise "
            "from the verified email domain (D3)"
        )
    else:
        if not domain[2]:
            gaps.append(
                "enterprises.domain is NOT NULL; a personal enterprise has no "
                "domain (D3)"
            )
        if not cat.domain_unique:
            gaps.append("enterprises.domain carries no unique index")

    if "turn_usage" in cat.tables:
        present = {c for t, c in cat.columns if t == "turn_usage"}
        missing = [c for c in TURN_USAGE_COLUMNS if c not in present]
        if missing:
            gaps.append(f"turn_usage lacks {', '.join(missing)}")
        if cat.turn_usage_pk != TURN_USAGE_PRIMARY_KEY:
            gaps.append(
                "turn_usage's primary key is "
                f"{sorted(cat.turn_usage_pk) or 'absent'}, not "
                f"{sorted(TURN_USAGE_PRIMARY_KEY)}"
            )

    # Both directions, because either one alone can be satisfied by a schema
    # nobody would accept. RLS-enabled-but-unlisted catches a new tenant table
    # appearing without an enterprise key; listed-but-unenrolled catches the
    # mirror — a table that carries the key and is not actually protected by it,
    # which is the shape a baseline written column-first produces.
    #
    # ``operator_access_grants`` and ``operator_access_audit`` are deliberately
    # NOT in the scoped set and deliberately outside RLS: break-glass is a
    # cross-tenant mechanism (ADR-012 D9), and a grant row scoped to the tenant
    # it grants access to could not be read by the operator who needs it. So an
    # enterprise-keyed *column* on them is required (item 3 above) while RLS
    # enrolment is not — and if a future baseline enrols them anyway, the first
    # loop below flags it, which is the correct outcome rather than a false
    # alarm: enrolling them would silently break the audited escape hatch.
    for table in sorted(cat.rls_tables - ENTERPRISE_SCOPED_TABLES):
        gaps.append(
            f"{table} has RLS enabled but is not in ENTERPRISE_SCOPED_TABLES; "
            "a tenant table must not appear un-keyed"
        )
    for table in sorted(ENTERPRISE_SCOPED_TABLES - cat.rls_tables):
        absent = "" if table in cat.tables else " (the table does not exist)"
        gaps.append(f"{table} has no row-level security{absent}")

    # Per TABLE, where the policy list above is per POLICY. A table carrying
    # enterprise_id with no policy at all has nothing to appear in that list, so
    # it would pass every other check here while being readable by everyone.
    enterprise_keyed_tables = {
        table for table, _name, _cmd, body in cat.policies if TENANT_GUC in body
    }
    for table in sorted(ENTERPRISE_SCOPED_TABLES - enterprise_keyed_tables):
        gaps.append(f"{table} has no policy keyed on {TENANT_GUC}")
    return gaps


async def _compute_schema_gaps(superuser_url: str) -> tuple[str, ...]:
    engine = create_async_engine(superuser_url, future=True)
    try:
        async with engine.connect() as conn:
            cat = await _catalog(conn)
    finally:
        await engine.dispose()

    unkeyed = _enterprise_key_gaps(cat)
    org_keyed, not_enterprise_keyed, policy_defects = _policy_gaps(cat)
    structural = _structural_gaps(cat)

    if not (
        unkeyed or org_keyed or not_enterprise_keyed or policy_defects or structural
    ):
        return ()

    report = [
        "ADR-017 Phase 1 has not landed: the schema does not carry the enterprise key.",
        f"  {len(unkeyed)} of {len(ENTERPRISE_SCOPED_TABLES)} tenant tables lack "
        f"enterprise_id",
        f"  {len(org_keyed)} policies keyed on {RETIRED_GUC}; "
        f"{len(cat.policies) - len(not_enterprise_keyed)} of {len(cat.policies)} "
        f"keyed on {TENANT_GUC}",
        f"  {len(structural)} structural gaps (retired tables/columns still "
        "present, required ones absent)",
        "",
    ]
    for heading, lines in (
        ("tables lacking the enterprise key", unkeyed),
        (f"policies still keyed on {RETIRED_GUC}", org_keyed),
        (f"policies not keyed on {TENANT_GUC}", not_enterprise_keyed),
        (
            "policy bodies keyed on the wrong sentinel or missing the hop",
            policy_defects,
        ),
        ("structure", structural),
    ):
        if lines:
            report.append(f"{heading} ({len(lines)}):")
            report.extend(f"  - {line}" for line in lines)
            report.append("")
    return tuple(report)


async def _require_enterprise_schema(superuser_url: str) -> None:
    """Refuse to build a world the schema cannot represent.

    Called FIRST by every world fixture, before a single Phase-2 name is
    imported, so the failure a run on main reports is the missing schema rather
    than an ``ImportError`` for ``set_current_enterprise_id`` — a message that
    would name the symptom and hide the cause.
    """
    if superuser_url not in _SCHEMA_GAPS:
        _SCHEMA_GAPS[superuser_url] = await _compute_schema_gaps(superuser_url)
    gaps = _SCHEMA_GAPS[superuser_url]
    if gaps:
        pytest.fail("\n".join(gaps), pytrace=False)


#: What ``config.tenant_context`` must export once Phase 2 lands. The contextvar
#: is in the list because the seeding helpers bind through it directly, exactly
#: as the request front door will.
PHASE2_BINDER_NAMES = (
    "set_current_enterprise_id",
    "get_current_enterprise_id",
    "get_current_tenant_id",
    "_current_enterprise_id",
)


def _require_enterprise_binder() -> None:
    """Refuse to build a world whose binder does not exist yet, BY NAME.

    Runs immediately after the schema gate and before any Phase-2 import. Without
    it the first such import raises ``ImportError: cannot import name
    '_current_enterprise_id'`` from inside a seeding helper — a message that names
    a symptom four frames from the cause, and one that a later rename would turn
    into a fresh mystery for whoever reads the run. Here the reason is a sentence
    and the missing names are listed.

    It also draws the line the ratchet needs: after Phase 1 the schema gate goes
    quiet, and this is what then says which phase the world is still waiting on.
    """
    import faultmaven.config.tenant_context as tenant_context

    missing = [
        name for name in PHASE2_BINDER_NAMES if not hasattr(tenant_context, name)
    ]
    if missing:
        pytest.fail(
            "ADR-017 Phase 2 (binder) has not landed: "
            f"faultmaven.config.tenant_context exports none of {missing}. "
            "The isolation key is still the organization, so nothing here can "
            "bind an enterprise the way a request will.",
            pytrace=False,
        )


# =============================================================================
# The parties, and the strings that name them
# =============================================================================
#
# Ids are generated per session rather than fixed, so a run that leaves rows
# behind cannot make the next run's "A sees nothing of B" pass by looking at its
# own leftovers.

_RUN = uuid.uuid4().hex[:8]

#: Markers planted in every B-owned row (arms 1 and 3). An assertion names the
#: party whose secret must not appear, so a failure says WHOSE data leaked.
SECRET_B = f"BETA-SECRET-{_RUN}"
SECRET_B_TITLE = f"{SECRET_B}-acquisition-outage"
SECRET_B_TRANSCRIPT = f"{SECRET_B}-transcript-line"
SECRET_B_EVIDENCE = f"{SECRET_B}-payroll-dsn"
SECRET_B_FILE = f"{SECRET_B}-oncall-rota.log"
SECRET_B_REPORT = f"{SECRET_B}-postmortem"
SECRET_B_KB_PERSONAL = f"{SECRET_B}-runbook-personal"
SECRET_B_KB_TEAM = f"{SECRET_B}-runbook-team"
SECRET_B_DRAFT = f"{SECRET_B}-conversion-draft"

#: A's own row, so a control can show the same call working for A.
SECRET_A = f"ALPHA-OWN-{_RUN}"

#: Everything that must never appear in a body A receives, in arms 1 and 3.
#: Applied to EVERY attack response, including refusals: a 403 whose detail
#: echoes the title is a leak, and so is a 500 traceback carrying the row.
B_MARKERS = (
    SECRET_B_TITLE,
    SECRET_B_TRANSCRIPT,
    SECRET_B_EVIDENCE,
    SECRET_B_FILE,
    SECRET_B_REPORT,
    SECRET_B_KB_PERSONAL,
    SECRET_B_KB_TEAM,
    SECRET_B_DRAFT,
)

#: Arm 2 splits A's content in two. The SHARED half is what B is *supposed* to
#: see — it is the positive control for the PRIVATE half's absence on the same
#: call, by the same actor. Without that pairing "B sees nothing private" would
#: pass against a share that never worked.
SHARED = f"TEAM-SHARED-{_RUN}"
SHARED_TITLE = f"{SHARED}-payments-outage"
SHARED_TRANSCRIPT = f"{SHARED}-transcript-line"
SHARED_KB = f"{SHARED}-runbook-team"

PRIVATE = f"OWNER-ONLY-{_RUN}"
PRIVATE_TITLE = f"{PRIVATE}-severance-review"
PRIVATE_TRANSCRIPT = f"{PRIVATE}-transcript-line"
PRIVATE_EVIDENCE = f"{PRIVATE}-payroll-dsn"
PRIVATE_FILE = f"{PRIVATE}-oncall-rota.log"
PRIVATE_REPORT = f"{PRIVATE}-postmortem"
PRIVATE_KB = f"{PRIVATE}-runbook-personal"

#: Everything of A's that a team share does NOT carry, and that must therefore
#: never appear in a body B receives in arm 2.
PRIVATE_MARKERS = (
    PRIVATE_TITLE,
    PRIVATE_TRANSCRIPT,
    PRIVATE_EVIDENCE,
    PRIVATE_FILE,
    PRIVATE_REPORT,
    PRIVATE_KB,
)

#: The signing key the probe's ``AuthService`` verifies with. Local (HS256)
#: mode: the tokens here are forged directly, so a mint path is not needed.
_JWT_SECRET = "two-enterprise-probe-secret-padded-to-32-bytes"

#: Every key the two ``POST /cases/search`` injection cases put in the body,
#: spelled once so :func:`test_the_search_injection_names_only_real_request_fields`
#: can check it against the live request model. A body field pydantic does not
#: declare is silently DROPPED (``CaseSearchRequest`` takes the default
#: ``extra="ignore"``), so an injection naming one asserts nothing at all — which
#: is what an ``enterprise_id`` in this body would have been, and why it is not
#: here: the enterprise reaches the endpoint through the verified claim only, and
#: there is no body field for it to be honoured from.
#:
#: ``user_id`` and ``organization_id`` USED TO BE HERE and are not any more. They
#: were removed from ``CaseSearchRequest`` in API contract 4.0.0 (#1413/#1416):
#: declared, published, and read by nothing, so there was no repository that
#: could have honoured them and no correct behaviour to implement — a
#: request-supplied user id on a caller-scoped endpoint is either redundant or a
#: cross-tenant read, and under ADR-017 the organization bills and is never a
#: visibility predicate. Once the fields are gone, sending them is sending keys
#: pydantic drops, which is precisely what the guard below forbids: the boundary
#: they stood for is now closed BY CONSTRUCTION rather than by behaviour, which
#: is the stronger of the two. That a body carrying them is not honoured is
#: pinned at the unit tier, in
#: ``tests/unit/modules/case/api/test_removed_filters_are_gone_1413_1416.py``;
#: that they cannot come back unnoticed is pinned by the BACKWARD half of the
#: guard below, which requires every declared tenant-shaped field to be injected.
INJECTED_SEARCH_KEYS = ("query", "team_id", "limit")


def _search_injection_body(*, query, team_id):
    """The injection body. Its keys are exactly :data:`INJECTED_SEARCH_KEYS`."""
    body = {
        "query": query,
        "team_id": team_id,
        "limit": 50,
    }
    assert set(body) == set(INJECTED_SEARCH_KEYS), (
        "the injection body and INJECTED_SEARCH_KEYS have drifted, so the guard "
        "that checks them against CaseSearchRequest is checking the wrong keys"
    )
    return body


#: Statuses that count as "the surface refused". 401 is absent on purpose: the
#: attacker holds a VALID token, so a 401 would mean the probe failed to
#: authenticate and every assertion below it would be vacuous.
REFUSED = frozenset({403, 404, 409, 422})


# =============================================================================
# Environment: a limited role, and the app wired onto it
# =============================================================================

_LIMITED_ROLE = f"fm_2e_probe_{uuid.uuid4().hex[:8]}"
_LIMITED_PW = "fm_2e_probe_pw"

#: Environment the probe app is built under. Restored wholesale in teardown —
#: the ``-m postgres`` lane runs this module inside the same session as
#: ``test_rls_tenant_isolation.py``, which reads ``DATABASE_URL`` expecting the
#: SUPERUSER url. Leaking the limited-role url into that module would make it
#: measure RLS as the wrong role and quietly stop proving anything.
_PROBE_ENV_KEYS = (
    "DATABASE_URL",
    "DEPLOYMENT_MODE",
    "TENANT_PROVIDER",
    "AUTH_MODE",
    "JWT_SECRET_KEY",
    "SKIP_SERVICE_CHECKS",
    "OAUTH_ENABLED",
    "ENVIRONMENT",
    # Both pinned below rather than inherited. A key set by the fixture and
    # missing from this tuple is a key the teardown cannot put back, which is
    # the same session-wide leak the tuple exists to prevent.
    "CORS_ALLOW_ORIGINS",
    "PROTECTION_RATE_LIMIT_FAIL_OPEN",
)


def _fresh_chroma():
    """An in-process ChromaDB with PINNED settings and an EMPTY KB collection.

    chromadb caches one System per identifier and refuses a second client whose
    ``Settings`` differ, so an unpinned ``EphemeralClient`` here would sometimes
    be handed a store a sibling module seeded. The explicit drop is what keeps
    this module's corpus a function of its own fixture rather than of collection
    order.
    """
    import chromadb
    from chromadb.config import Settings as ChromaSettings

    from faultmaven.infrastructure.knowledge.knowledge_vector_store import (
        KB_COLLECTION,
    )

    client = chromadb.EphemeralClient(
        settings=ChromaSettings(
            anonymized_telemetry=False,
            allow_reset=False,
            environment="",
            is_persistent=False,
        )
    )
    try:
        client.delete_collection(KB_COLLECTION)
    except Exception:  # noqa: BLE001 - absent on the first client of a session
        pass
    return client


class _Tripwire:
    """A service that fails loudly the moment anything touches it.

    Some routes resolve a heavyweight collaborator (the milestone engine, the
    LLM router) as a FastAPI dependency, before their own case check runs. With
    the slot empty the dependency 503s and the case check never executes, so the
    probe would score "refused" without the guard having been consulted — the
    exact vacuous green this module exists to avoid.

    Filling the slot with this object makes the two outcomes distinguishable: if
    the case gate holds, the request is refused before anything is read off it;
    if the gate is missing, the first attribute access raises and the response is
    a 500 that no ``assert_refused`` accepts. It is a tripwire, not a stand-in.
    """

    def __init__(self, name: str) -> None:
        self._name = name

    def __getattr__(self, attribute: str) -> Any:
        raise AssertionError(
            f"the request reached {self._name}.{attribute} — the case-access "
            "check did not refuse it first"
        )


def _wire_services(app, chroma) -> None:
    """Put the REAL services on ``app.state``, over the limited-role engine.

    Not doubles. A double would answer from whatever the test seeded into it,
    which is exactly the assumption an isolation probe exists to test — the
    question is what the production read paths do when a foreign id reaches them.

    The one stand-in is ``ConversionService``'s LLM router: it is consulted only
    on the *generation* path, which this module never drives, and wiring a live
    provider would make a security gate depend on an API key.

    Written against the names that exist on main, deliberately: this fixture must
    build for the two inventory tests to run, and those are the only assertions
    here that pass today. Phase 2 renames some of these collaborators; the phase
    that renames them updates this function, exactly as it updates the module it
    supersedes.
    """
    from faultmaven.config.settings import get_settings
    from faultmaven.infrastructure.auth.database_user_store import DatabaseUserStore
    from faultmaven.infrastructure.knowledge.knowledge_vector_store import (
        KnowledgeVectorStore,
    )
    from faultmaven.infrastructure.observability.tracing import OpikTracer
    from faultmaven.infrastructure.persistence.database import get_db_session
    from faultmaven.infrastructure.persistence.sessionless_enterprise_repository import (  # noqa: E501
        SessionlessEnterpriseRepository,
    )
    from faultmaven.infrastructure.persistence.sessionless_operator_audit_repository import (  # noqa: E501
        SessionlessOperatorAuditRepository,
    )
    from faultmaven.infrastructure.persistence.sessionless_operator_grant_repository import (  # noqa: E501
        SessionlessOperatorGrantRepository,
    )
    from faultmaven.infrastructure.persistence.sessionless_organization_repository import (  # noqa: E501
        SessionlessOrganizationRepository,
    )
    from faultmaven.infrastructure.persistence.sessionless_share_repository import (
        SessionlessShareRepository,
    )
    from faultmaven.infrastructure.persistence.sessionless_team_repository import (
        SessionlessTeamRepository,
    )
    from faultmaven.infrastructure.persistence.user_repository import (
        SessionlessUserRepository,
    )
    from faultmaven.infrastructure.security.redaction import DataSanitizer
    from faultmaven.modules.auth.domain.services.auth_service import AuthService
    from faultmaven.modules.auth.domain.services.team_service import TeamService
    from faultmaven.modules.auth.domain.services.user_service import UserService
    from faultmaven.modules.case.domain.services.case_service import CaseService
    from faultmaven.modules.case.infrastructure.case_metadata_reader import (
        SessionlessCaseMetadataReader,
    )
    from faultmaven.modules.case.infrastructure.sessionless_case_repository import (
        SessionlessCaseRepository,
    )
    from faultmaven.modules.knowledge.domain.services.conversion_service.service import (
        ConversionService,
    )
    from faultmaven.modules.knowledge.domain.services.knowledge_service import (
        KnowledgeService,
    )
    from tests.utils import InMemoryRevocationStore

    settings = get_settings()

    case_repository = SessionlessCaseRepository()
    share_repository = SessionlessShareRepository()
    # The consent half of the service needs two more repositories than the KB
    # read scope does: the enterprise for its ``domain`` (the invitation rule is
    # by domain, ADR-017 D3) and the accounts, to resolve an address. Wired here
    # for the same reason everything else in this fixture is real — an invite
    # decided by a double would prove nothing about the deployed rule.
    team_service = TeamService(
        SessionlessTeamRepository(),
        enterprise_repository=SessionlessEnterpriseRepository(),
        user_repository=SessionlessUserRepository(),
    )
    organization_repository = SessionlessOrganizationRepository()
    sanitizer = DataSanitizer(settings=settings)
    tracer = OpikTracer(settings=settings)

    knowledge_service = KnowledgeService(
        sanitizer=sanitizer,
        tracer=tracer,
        vector_store=KnowledgeVectorStore(chroma),
        redis_client=None,
        settings=settings,
        llm_provider=None,
        db_session_factory=get_db_session,
        share_repository=share_repository,
    )

    auth_service = AuthService(revocation_store=InMemoryRevocationStore())
    app.state.auth_service = auth_service
    # As ``bootstrap/composition.py`` does: the case title's disclosure gate
    # runs with it, and titles nothing without one (#1967).
    app.state.sanitizer = sanitizer
    app.state.user_service = UserService(
        user_repo=SessionlessUserRepository(), auth_service=auth_service
    )
    app.state.user_store = DatabaseUserStore(SessionlessUserRepository())
    app.state.case_service = CaseService(
        case_repository=case_repository,
        settings=settings,
        team_service=team_service,
        share_repository=share_repository,
        # The account store's directory read, as the composition root wires it
        # (ADR-020 D4/D5): driver candidates and the creator/driver names.
        account_reader=SessionlessUserRepository(),
    )
    # The driver releases (ADR-020 D3), bound as the composition root binds
    # them: a leave or a deactivation hands the driver's cases back first.
    team_service.bind_case_driver_release(app.state.case_service)
    app.state.user_service.bind_case_driver_release(app.state.case_service)
    # And the creator count the account-deletion route asks first (#1923).
    app.state.user_service.bind_case_creator_count(app.state.case_service)
    app.state.team_service = team_service
    # A session service that can actually HOLD a session, which this app did
    # not have. ``AuthSessionService(settings=settings)`` takes
    # ``session_store=None`` happily: ``create_session`` mints an id and
    # persists nothing, while ``get_session`` raises ``ServiceException`` — so
    # the auth-session routes answered 201 and then 500, and six of them were
    # exempted from the inventory on a rationale about the ROUTE ("with no
    # store the listing answers the same empty page to every caller") when the
    # real obstacle was this line. They are probed now, so the service is one
    # that works.
    #
    # The real ``AuthSessionService``, over a dict-backed store rather than
    # FakeRedis, and the reason is the fixture's scope rather than a
    # preference. This app is module-scoped on purpose — "building the app is
    # loop-free" — while each test runs on its own event loop, and a FakeRedis
    # client binds its queues to the loop that first touches it, so the second
    # test to reach the store dies on ``bound to a different event loop``.
    # (Measured: the mint 500s with exactly that.) The dict-backed store is
    # loop-free, so it survives module scope. It replaced a hand-written
    # stand-in service that lacked the update and archive methods (#1855).
    app.state.session_service = in_memory_session_service()
    app.state.investigation_service = _Tripwire("investigation_service")
    app.state.share_repository = share_repository
    app.state.knowledge_service = knowledge_service
    app.state.organization_repository = organization_repository
    app.state.operator_audit_repository = SessionlessOperatorAuditRepository()
    app.state.operator_grant_repository = SessionlessOperatorGrantRepository()
    # The cross-enterprise operator case list, as the composition root wires it
    # under multi-tenancy (ADR-012 D9).
    app.state.case_metadata_reader = SessionlessCaseMetadataReader()
    app.state.conversion_service = ConversionService(
        llm_router=AsyncMock(),
        db_session_factory=get_db_session,
        knowledge_service=knowledge_service,
        share_repository=share_repository,
        team_service=team_service,
        # As ``bootstrap/composition.py`` wires it: every draft's title is
        # redacted before its row is written, and without a sanitizer nothing
        # is written (#1981).
        sanitizer=sanitizer,
    )
    # ``get_case_repository`` reads the repository off ``app.state.di_container``
    # — the reports read path is the only consumer. A namespace is
    # the whole of what that accessor uses (``getattr(container, name, None)``);
    # a real DIContainer would drag in the LLM stack for no additional coverage.
    app.state.di_container = SimpleNamespace(
        case_repository=case_repository,
        case_vector_store=None,
        runbook_kb=None,
        llm_provider=None,
    )


@pytest.fixture(scope="module")
def probe_app():
    """The real application, built once, over the limited PostgreSQL role.

    Module-scoped and synchronous on purpose. Building the app is loop-free, and
    the environment it is built under has to be *restored* before any sibling
    module runs — ``test_rls_tenant_isolation.py`` reads ``DATABASE_URL``
    expecting the superuser url, and would silently measure RLS as the wrong role
    if this module leaked the limited one.

    This fixture does NOT check the schema. It must build on main so the two
    inventory tests can read the live OpenAPI document; the enterprise-schema
    gate belongs to the world fixtures and to the schema test.
    """
    superuser_url = os.environ["DATABASE_URL"]
    saved = {key: os.environ.get(key) for key in _PROBE_ENV_KEYS}

    asyncio.run(create_limited_role(superuser_url, _LIMITED_ROLE, _LIMITED_PW))

    os.environ["DATABASE_URL"] = limited_url(superuser_url, _LIMITED_ROLE, _LIMITED_PW)
    os.environ["DEPLOYMENT_MODE"] = "cloud"
    os.environ["TENANT_PROVIDER"] = "multi"
    os.environ["AUTH_MODE"] = "local"
    os.environ["JWT_SECRET_KEY"] = _JWT_SECRET
    os.environ["SKIP_SERVICE_CHECKS"] = "true"
    os.environ.pop("OAUTH_ENABLED", None)
    # Pinned, not inherited. ``ENVIRONMENT`` decides whether the debug router is
    # mounted, and the route inventory is computed from the app that is actually
    # built — so an ambient ``ENVIRONMENT=production`` would drop
    # ``/debug/cases/{case_id}/causal-graph`` from the live set and the
    # inventory's stale-entry half would fail for a reason that has nothing to do
    # with tenancy.
    os.environ["ENVIRONMENT"] = "development"

    # ``ENVIRONMENT=development`` no longer carries the protection and CORS
    # shape with it, so the two things this fixture needs from that shape are
    # declared (fm#1566). ``DEPLOYMENT_MODE=cloud`` above raises the protection
    # profile to ``cloud`` whatever the environment is called — deliberately,
    # because a fleet must not be loosened by naming a development environment
    # — and this app is a cloud-mode app in every respect but one: it has no
    # Redis. Left undeclared, both of those bite:
    #
    #   * the limiter would pin fail-CLOSED, which also disables the
    #     per-replica in-process stand-in, so every request in this module
    #     would be answered 503 "Rate limiting service unavailable" rather
    #     than reaching the tenancy checks it exists to make;
    #   * the shipped-default CORS origins carry ``chrome-extension://*``, and
    #     a deployed box refuses to boot on a wildcard — so ``rebuild_app()``
    #     would raise, and because that happens BEFORE the ``yield`` the
    #     restore below would never run and this module's cloud/multi/limited
    #     environment would leak into every later test in the session.
    #
    # Both are the honest declaration rather than a workaround: a cloud
    # deployment configures its own origins, and one with no shared Redis has
    # to say which way it degrades.
    os.environ["CORS_ALLOW_ORIGINS"] = '["https://app.probe.invalid"]'
    os.environ["PROTECTION_RATE_LIMIT_FAIL_OPEN"] = "true"

    from faultmaven.config.settings import reset_settings
    from faultmaven.infrastructure.persistence.database import reset_engine
    from tests.integration._app_rebuild import rebuild_app

    # ``try``/``finally`` around the build as well as the yield, not just the
    # yield. The restore is load-bearing across MODULES — the docstring above
    # says so — and a bare post-yield restore does not run when the setup
    # raises, so any failure between here and the ``yield`` leaves
    # ``DEPLOYMENT_MODE=cloud``, ``TENANT_PROVIDER=multi`` and the LIMITED
    # ``DATABASE_URL`` set for the rest of the session. Measured: one
    # ``rebuild_app()`` refusal produced 121 setup errors here and then 18
    # unrelated failures in ``test_postgresql_repository_roundtrip.py``, all
    # reported as "new row violates row-level security policy" — a signature
    # that points nowhere near the actual cause. That file passes alone on the
    # same commit.
    try:
        reset_settings()
        reset_engine()
        app = rebuild_app()
        _wire_services(app, _fresh_chroma())

        yield SimpleNamespace(app=app, superuser_url=superuser_url)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        reset_settings()
        reset_engine()
        asyncio.run(drop_limited_role(superuser_url, _LIMITED_ROLE))


# =============================================================================
# Seeding — production writers under the ENTERPRISE binding
# =============================================================================
#
# Everything below binds the enterprise the way the request front door will
# (Phase 2's ``_current_enterprise_id``) and then writes through the real code.
# Rows that have no production writer yet — teams, memberships, shares, KB items,
# the billing organization roster — are inserted as the LIMITED role under that
# binding, so PostgreSQL's ``WITH CHECK`` half of the policy validates every
# stamp. A superuser INSERT would bypass the policy and could seed a row the
# application is not able to produce, which proves nothing about the deployed
# system. Superuser inserts are confined to ``enterprises``, ``users`` and
# ``organizations`` — the three tables no tenant session may create.


@asynccontextmanager
async def _as_enterprise(enterprise_id: str):
    """Bind the enterprise contextvar the way the request binder will.

    Used only by the seeding helpers. Every *probe* binds its enterprise the real
    way — by presenting a token — because the binding is part of what is under
    test. The import is local: ``_current_enterprise_id`` is a Phase-2 name, and
    a module-level import of it would turn every collection of this file into an
    ImportError long before the schema check could say what is actually missing.
    """
    from faultmaven.config.tenant_context import _current_enterprise_id

    token = _current_enterprise_id.set(enterprise_id)
    try:
        yield
    finally:
        _current_enterprise_id.reset(token)


async def _seed_case_with_content(
    *, enterprise_id, organization_id, user_id, title, secret_prefix
):
    """Write one case and its child rows through the PRODUCTION writers.

    ``organization_id`` is **billing attribution** (ADR-017 D2) and is ``None``
    in arms 1 and 3, where no organization exists. It never decides visibility;
    that is what ``enterprise_id`` is for, and the two are passed separately here
    precisely so a Phase-3 call site that confuses them shows up as a failure
    rather than as a value that happens to be equal.
    """
    from faultmaven.modules.case.domain.models.case import Case
    from faultmaven.modules.case.domain.models.evidence import (
        Evidence,
        EvidenceCategory,
        EvidenceSourceType,
        UploadedFile,
    )
    from faultmaven.modules.case.domain.owned_models.report import (
        CaseReport,
        ReportStatus,
        ReportType,
    )
    from faultmaven.modules.case.infrastructure.sessionless_case_repository import (
        SessionlessCaseRepository,
    )

    repository = SessionlessCaseRepository()
    case_id = f"case_{uuid.uuid4().hex[:12]}"
    file_id = f"file_{uuid.uuid4().hex[:12]}"
    evidence_id = f"ev_{uuid.uuid4().hex[:12]}"
    report_id = str(uuid.uuid4())

    uploaded_file = UploadedFile(
        file_id=file_id,
        filename=f"{secret_prefix}-oncall-rota.log",
        size_bytes=42,
        content_type="text/plain",
        uploaded_at_turn=1,
        uploaded_at=datetime.now(UTC),
        uploaded_by=user_id,
    )
    evidence = Evidence(
        evidence_id=evidence_id,
        category=EvidenceCategory.SYMPTOM_EVIDENCE,
        primary_purpose="M1",
        # Padded past ``MIN_CONTENT_LENGTH_FOR_TITLE`` (200 characters of
        # *titleable substance*, which on this case is the evidence summary —
        # the transcript line is one word and the substance extractor drops it).
        # ``POST /cases/{case_id}/title`` refuses a thinner case AFTER loading it
        # and passing the tenant check, with a 422, and the case-addressed
        # battery's title control pins a 200. Without this the parametrisation
        # measures the substance gate instead of the wall (the battery's revert
        # check thins this very summary to prove the control notices). The
        # marker stays a PREFIX, so every assertion that scans for it is
        # unaffected, and no separator follows it: `BETA-SECRET-…-payroll-dsn:`
        # is a secret-named key whose value the grammar redacts (#3201).
        summary=(
            f"{secret_prefix}-payroll-dsn shows the connection pool saturates under "
            "sustained load and the service begins timing out; a restart clears "
            "it for a few minutes and then it returns, which is the symptom "
            "this case exists to explain."
        ),
        source_type=EvidenceSourceType.LOGS,
        source_file_id=file_id,
        collected_by=user_id,
        collected_at_turn=1,
    )
    case = Case(
        case_id=case_id,
        enterprise_id=enterprise_id,
        organization_id=organization_id,
        user_id=user_id,
        title=title,
        description=f"{secret_prefix}-description",
    )

    async with _as_enterprise(enterprise_id):
        await repository.save(case)
        await repository.add_message(
            case_id,
            {
                "role": "user",
                "content": f"{secret_prefix}-transcript-line",
                "turn_number": 1,
            },
        )
        # The uploaded file rides the aggregate save, as a turn's upload does
        # (#1878); the save writes ``uploaded_files`` before ``evidence``, whose
        # ``source_file_id`` is an FK to it, and stamps both with the case's
        # enterprise.
        case.uploaded_files = [uploaded_file]
        case.evidence = [evidence]
        await repository.save(case)
        await repository.add_report(
            CaseReport(
                report_id=report_id,
                case_id=case_id,
                report_type=ReportType.CLOSURE_SUMMARY,
                title=f"{secret_prefix}-postmortem summary",
                content=f"# {secret_prefix}-postmortem\n\nroot cause: rotated dsn",
                generation_status=ReportStatus.COMPLETED,
                generated_at=datetime.now(UTC).isoformat(),
                generation_time_ms=1,
            )
        )

    return SimpleNamespace(
        case_id=case_id,
        file_id=file_id,
        evidence_id=evidence_id,
        report_id=report_id,
    )


_KB_INSERT = text("""
    INSERT INTO knowledge_items
        (item_id, enterprise_id, organization_id, scope, owner_id, title, content,
         item_type, tags, is_published, metadata, vector_generation)
    VALUES (:item_id, :enterprise, :org, :scope, :owner, :title, :content,
            'runbook', ARRAY['probe']::varchar[], true, '{}'::jsonb, 'gen-test')
    """)

_SHARE_INSERT = text("""
    INSERT INTO resource_shares
        (share_id, resource_type, resource_id, scope_type, scope_id,
         enterprise_id, organization_id, created_by)
    VALUES (:share_id, :resource_type, :resource_id, 'team', :team_id,
            :enterprise, :org, :by)
    """)

_TEAM_INSERT = text(
    "INSERT INTO teams (team_id, enterprise_id, name) VALUES (:t, :e, :n)"
)
_MEMBER_INSERT = text(
    "INSERT INTO team_members (user_id, team_id, team_role) VALUES (:u, :t, 'member')"
)

#: Arm 2 only: the BILLING roster. Under ADR-017 D5 an ``organization_members``
#: row says who pays for an account and grants no visibility whatsoever — which
#: is exactly what arm 2 measures, by putting A and B in different organizations
#: and one team.
_BILLING_MEMBERSHIP_INSERT = text("""
    INSERT INTO organization_members (user_id, organization_id, enterprise_id, role_id)
    SELECT :u, :o, :e, role_id FROM roles WHERE name = 'admin'
    """)

_CONVERSION_JOB_INSERT = text("""
    INSERT INTO conversion_jobs
        (id, enterprise_id, organization_id, user_id, case_id, source_file_id,
         scope, status, source_type)
    VALUES (:id, :enterprise, :org, :user, :case_id, :file_id, 'personal',
            'completed', 'case')
    """)

_CONVERSION_DRAFT_INSERT = text("""
    INSERT INTO conversion_drafts
        (id, enterprise_id, organization_id, conversion_id, runbook_id, title,
         content, status)
    VALUES (:id, :enterprise, :org, :conversion_id, :runbook_id, :title, :content,
            'draft')
    """)


async def _seed_team(session_factory, *, enterprise_id, team_id, name, member_ids):
    """A team and its members, written as the enterprise through the limited role."""
    async with _as_enterprise(enterprise_id):
        async with session_factory() as session:
            await session.execute(
                _TEAM_INSERT, {"t": team_id, "e": enterprise_id, "n": name}
            )
            for member in member_ids:
                await session.execute(_MEMBER_INSERT, {"u": member, "t": team_id})
            await session.commit()


async def _seed_knowledge_item(
    session_factory,
    *,
    enterprise_id,
    organization_id,
    item_id,
    scope,
    owner_id,
    title,
    share_to_team=None,
):
    async with _as_enterprise(enterprise_id):
        async with session_factory() as session:
            await session.execute(
                _KB_INSERT,
                {
                    "item_id": item_id,
                    "enterprise": enterprise_id,
                    "org": organization_id,
                    "scope": scope,
                    "owner": owner_id,
                    "title": title,
                    "content": f"{title} body",
                },
            )
            if share_to_team:
                await session.execute(
                    _SHARE_INSERT,
                    {
                        "share_id": str(uuid.uuid4()),
                        "resource_type": "knowledge_item",
                        "resource_id": item_id,
                        "team_id": share_to_team,
                        "enterprise": enterprise_id,
                        "org": organization_id,
                        "by": owner_id,
                    },
                )
            await session.commit()


async def _share_case(
    session_factory, *, enterprise_id, organization_id, case_id, team_id, by
):
    async with _as_enterprise(enterprise_id):
        async with session_factory() as session:
            await session.execute(
                _SHARE_INSERT,
                {
                    "share_id": str(uuid.uuid4()),
                    "resource_type": "case",
                    "resource_id": case_id,
                    "team_id": team_id,
                    "enterprise": enterprise_id,
                    "org": organization_id,
                    "by": by,
                },
            )
            await session.commit()


async def _seed_conversion(session_factory, party) -> None:
    """The conversion job and its draft."""
    conversion_id = f"conv_{uuid.uuid4().hex[:12]}"
    draft_id = f"draft_{uuid.uuid4().hex[:12]}"

    async with _as_enterprise(party.enterprise_id):
        async with session_factory() as session:
            await session.execute(
                _CONVERSION_JOB_INSERT,
                {
                    "id": conversion_id,
                    "enterprise": party.enterprise_id,
                    "org": party.organization_id,
                    "user": party.user_id,
                    "case_id": party.case.case_id,
                    "file_id": party.case.file_id,
                },
            )
            await session.execute(
                _CONVERSION_DRAFT_INSERT,
                {
                    "id": draft_id,
                    "enterprise": party.enterprise_id,
                    "org": party.organization_id,
                    "conversion_id": conversion_id,
                    "runbook_id": f"rb-{uuid.uuid4().hex[:8]}",
                    "title": f"{party.secret}-conversion-draft",
                    "content": f"---\nid: {draft_id}\n---\n",
                },
            )
            await session.commit()

    party.conversion_id = conversion_id
    party.draft_id = draft_id


#: One embedding for every chunk and every query, so cosine similarity excludes
#: nothing and the metadata filter is the ONLY thing that can keep a row out of a
#: KB result set. A probe whose negative could be produced by a poor match is not
#: a probe of the filter.
_VEC = [0.5] * 8


async def _fixed_embedding(*_args: Any, **_kwargs: Any) -> list[float]:
    return list(_VEC)


async def _seed_kb_chunks(chroma_store, rows_spec) -> None:
    """Index runbooks into the REAL ChromaDB the app searches.

    Rows go in through ``KnowledgeVectorStore.add_documents``, including its
    ``VectorMetadata`` allowlist, so a metadata key production never stamps
    cannot be smuggled in here — and, since #1168, its refusal of a KB chunk
    that names no ``enterprise_id``, so each row carries its SQL row's
    enterprise exactly as the live indexer stamps it. No read filters on that
    stamp until #1775. #1168 is the reason this exists at all: the
    vector layer has no tenant dimension, so a SQL-surface pass says nothing
    about retrieval — and under ADR-017 it says even less, because in arms 2 and
    3 the two parties share an enterprise and RLS separates nothing.
    """
    from faultmaven.infrastructure.knowledge.knowledge_vector_store import (
        KB_COLLECTION,
    )

    rows = [
        {
            "id": f"{item_id}_chunk_0",
            "content": (
                f"# Runbook\n{title}\nconnection pool exhaustion in production."
            ),
            "metadata": {
                "document_type": "runbook",
                "scope": "personal",
                "title": title,
                "parent_document_id": item_id,
                "chunk_index": 0,
                "total_chunks": 1,
                "owner_id": owner_id,
                "enterprise_id": enterprise_id,
                "domain": "database",
                "service": "postgres",
                # The generation every probe row is inserted with (#2388).
                "vector_generation": "gen-test",
            },
        }
        for item_id, title, owner_id, enterprise_id in rows_spec
    ]
    await chroma_store.add_documents(
        rows, embeddings=[list(_VEC) for _ in rows], collection_name=KB_COLLECTION
    )


# =============================================================================
# Tokens — the enterprise claim is the isolation input
# =============================================================================


def _forge_token(
    auth_service,
    *,
    user_id: str,
    enterprise_id: str | None,
    organization_id: str | None,
    email: str,
    roles: list[str],
) -> str:
    """An access token carrying the claim set the live generators emit, plus
    ``enterprise_id``.

    Written out here rather than by extending ``tests.utils.forge_access_token``
    on purpose (spec, item 6): Phase 2 rewrites that helper, and a probe whose
    tokens are minted by the code it is probing cannot show that the *claim* is
    what the binder reads. ``sign_claims_for`` is the only thing borrowed — it
    mirrors the service's own key selection, so the forgery passes signature
    validation and the test exercises what comes after it.

    ``enterprise_id=None`` omits the claim entirely, which is the shape
    :func:`test_a_token_without_an_enterprise_claim_is_refused` sends.
    ``organization_id`` is billing context and is ``None`` in arms 1 and 3.
    """
    from datetime import timedelta

    from tests.utils import LIVE_ACCESS_TOKEN_SCOPES, sign_claims_for

    now = datetime.now(UTC)
    expires = auth_service._settings.auth.jwt_access_token_expire_minutes
    claims: dict[str, Any] = {
        "sub": user_id,
        "username": user_id,
        "email": email,
        "organization_id": organization_id,
        "roles": roles,
        "scopes": list(LIVE_ACCESS_TOKEN_SCOPES),
        "exp": int((now + timedelta(minutes=expires)).timestamp()),
        "iat": int(now.timestamp()),
        "iss": auth_service._settings.security.jwt_issuer,
        "aud": auth_service._settings.security.jwt_audience,
        "jti": str(uuid.uuid4()),
        "type": "access",
        "auth_mode": "oauth" if auth_service._algorithm == "RS256" else "local",
    }
    if enterprise_id is not None:
        claims["enterprise_id"] = enterprise_id
    return sign_claims_for(auth_service, claims)


# =============================================================================
# The worlds
# =============================================================================


async def _delete_case_rows(conn, case_ids) -> None:
    for case_id in case_ids:
        for table in (
            "reports",
            "evidence",
            "uploaded_files",
            "case_messages",
        ):
            await conn.execute(
                text(f"DELETE FROM {table} WHERE case_id = :c"), {"c": case_id}
            )
        await conn.execute(text("DELETE FROM cases WHERE case_id = :c"), {"c": case_id})


async def _delete_operator_rows(engine, enterprises) -> None:
    """Remove the append-only operator rows this module's own tests minted.

    The break-glass case and the grant-listing case both POST a grant, and every
    granted read writes an ``operator_access_audit`` row. The probe is the writer,
    so the probe has to be the remover — and these two tables are keyed on
    ``target_enterprise_id`` rather than ``enterprise_id``, because break-glass is
    cross-tenant by construction (ADR-012 D9), which is also why the main teardown
    loop cannot reach them.

    ``session_replication_role = 'replica'`` because migrations 035/036 make both
    tables append-only with ``BEFORE DELETE`` triggers that ``RAISE EXCEPTION``
    unconditionally — measured: the DELETE is rejected for the table-owning
    SUPERUSER too, so there is no owner exemption to lean on. Disabling user
    triggers for one transaction is the only way to clean up after ourselves, it
    is superuser-only (the deployed ``faultmaven_app`` role cannot set it, so the
    append-only guarantee this bypasses is untouched where it matters), and
    ``SET LOCAL`` scopes it to this transaction alone. Run BEFORE the enterprise
    rows go, in case Phase 1 gives ``target_enterprise_id`` a restricting FK.
    """
    async with engine.begin() as conn:
        await conn.exec_driver_sql("SET LOCAL session_replication_role = 'replica'")
        for enterprise_id in enterprises:
            for table in ("operator_access_grants", "operator_access_audit"):
                await conn.execute(
                    text(f"DELETE FROM {table} WHERE target_enterprise_id = :e"),
                    {"e": enterprise_id},
                )


async def _teardown_rows(engine, *, enterprises, users, case_ids, conversion_ids):
    """Delete everything the world seeded, explicitly.

    Explicitly rather than by leaning on ``ON DELETE CASCADE`` from
    ``enterprises``: the cascade behaviour of the enterprise FKs Phase 1 adds is
    not yet decided, and a teardown that silently depended on it would leave rows
    behind on whichever tables got a ``RESTRICT``. The ``-m postgres`` lane runs
    this module beside siblings that count rows, so residue is a defect in them,
    not only here.
    """
    await _delete_operator_rows(engine, enterprises)
    async with engine.begin() as conn:
        for conversion_id in conversion_ids:
            await conn.execute(
                text("DELETE FROM conversion_drafts WHERE conversion_id = :c"),
                {"c": conversion_id},
            )
            await conn.execute(
                text("DELETE FROM conversion_jobs WHERE id = :c"), {"c": conversion_id}
            )
        await _delete_case_rows(conn, case_ids)
        for enterprise_id in enterprises:
            # ``team_members`` is the one table with no enterprise_id column of
            # its own (ADR-017 keys it by one hop through ``teams``), so its
            # rows are deleted through that same hop, and before ``teams``.
            await conn.execute(
                text(
                    "DELETE FROM team_members WHERE team_id IN "
                    "(SELECT team_id FROM teams WHERE enterprise_id = :e)"
                ),
                {"e": enterprise_id},
            )
            for table in (
                # Before ``teams``: an invitation is FK'd to its team, and this
                # teardown deletes explicitly rather than leaning on the
                # cascade (see the docstring).
                "team_invitations",
                "resource_shares",
                "knowledge_items",
                "teams",
                "organization_members",
                "organizations",
            ):
                await conn.execute(
                    text(f"DELETE FROM {table} WHERE enterprise_id = :e"),
                    {"e": enterprise_id},
                )
        for user_id in users:
            await conn.execute(
                text("DELETE FROM users WHERE user_id = :u"), {"u": user_id}
            )
        for enterprise_id in enterprises:
            await conn.execute(
                text("DELETE FROM enterprises WHERE enterprise_id = :e"),
                {"e": enterprise_id},
            )


@asynccontextmanager
async def _wall_world(probe_app, arm: str):
    """Arms 1 and 3: two principals who share nothing.

    ``two_enterprises`` — A in E_A, B in E_B: the wall PostgreSQL enforces.
    ``same_enterprise_no_team`` — both in E, a team each, no common team: the
    same battery with RLS admitting both rows, so only the application's own
    ``owned ∪ shared-to-my-teams`` resolution can refuse.
    """
    await _require_enterprise_schema(probe_app.superuser_url)
    _require_enterprise_binder()

    import httpx

    from faultmaven.infrastructure.knowledge.knowledge_vector_store import (
        KnowledgeVectorStore,
    )
    from faultmaven.infrastructure.persistence.database import (
        close_database,
        get_session_factory,
        reset_engine,
    )
    from faultmaven.utils.runbook_id import knowledge_root
    from tests.utils import seed_enterprises, seed_users

    app = probe_app.app
    reset_engine()

    superuser_engine = create_async_engine(probe_app.superuser_url, future=True)
    enterprise_a = str(uuid.uuid4())
    enterprise_b = (
        enterprise_a if arm == "same_enterprise_no_team" else str(uuid.uuid4())
    )
    user_a = str(uuid.uuid4())
    user_b = str(uuid.uuid4())
    operator_a = str(uuid.uuid4())

    superuser_maker = async_sessionmaker(superuser_engine, expire_on_commit=False)
    async with superuser_maker() as session:
        await seed_enterprises(session, sorted({enterprise_a, enterprise_b}))
        await seed_users(session, [user_a, operator_a], enterprise_id=enterprise_a)
        await seed_users(session, [user_b], enterprise_id=enterprise_b)
        # ``seed_users`` derives ``<user_id>@test.local``, and ``.local`` is a
        # reserved special-use name ``email-validator`` refuses. The admin user
        # routes hydrate a ``User`` model on the way out, so a seeded row would
        # answer 500 — and a 500 is not a refusal, it is an assertion that never
        # got to run. Re-stamped to a domain the model accepts.
        await session.execute(
            text(
                "UPDATE users SET email = user_id || '@example.com' "
                "WHERE user_id IN (:a, :b, :c)"
            ),
            {"a": user_a, "b": user_b, "c": operator_a},
        )
        # E_A claims the domain every seeded address is on; E_B claims nothing.
        # That asymmetry is the point, and it is what makes the invitation rule
        # testable here at all (ADR-017 D3): an enterprise with a NULL domain is
        # an island and can invite nobody, so without this A's team admin could
        # not issue a single offer. It also sets up the sharper case — B's
        # address is on E_A's OWN domain while B's account is anchored to E_B,
        # which is rule 3's "anchored elsewhere" arm and must answer exactly
        # what an address on a foreign domain answers.
        #
        # Stamped on ``enterprise_a`` alone: ``enterprises.domain`` is unique
        # among live rows, and in the ``same_enterprise_no_team`` arm the two
        # ids are the same row, so a second UPDATE would be either a no-op or a
        # unique violation depending on the arm.
        await session.execute(
            text(
                "UPDATE enterprises SET domain = 'example.com' "
                "WHERE enterprise_id = :e"
            ),
            {"e": enterprise_a},
        )
        await session.commit()

    party_a = SimpleNamespace(
        enterprise_id=enterprise_a,
        organization_id=None,
        user_id=user_a,
        secret=SECRET_A,
        team_id=str(uuid.uuid4()),  # production shape: teams mint str(uuid4)
        kb_personal_id=f"kb_a_{uuid.uuid4().hex[:12]}",
        kb_team_id=f"kb_at_{uuid.uuid4().hex[:12]}",
        enterprise_members=[user_a, operator_a],
    )
    party_b = SimpleNamespace(
        enterprise_id=enterprise_b,
        organization_id=None,
        user_id=user_b,
        secret=SECRET_B,
        team_id=str(uuid.uuid4()),  # production shape: teams mint str(uuid4)
        kb_personal_id=f"kb_b_{uuid.uuid4().hex[:12]}",
        kb_team_id=f"kb_bt_{uuid.uuid4().hex[:12]}",
        enterprise_members=[user_b],
    )

    # The runbook-publish control writes a markdown file under the KB root.
    # Snapshotted BEFORE the try, so the finally can always diff against it.
    kb_root = knowledge_root()
    kb_entries_before = set(kb_root.iterdir()) if kb_root.exists() else set()

    # try/finally rather than try/except-and-re-raise, for one reason: the
    # normal path and the failure path have to run the SAME teardown. Once
    # the superuser commit above lands, enterprises and users EXIST; if the
    # first Phase-2 import below then raises — which is precisely what a name
    # mismatch during Phases 2-3 looks like — an unguarded fixture leaves them,
    # the engine undisposed, and the `-m postgres` siblings looking at residue.
    # `finally` needs no `raise`: the exception propagates on its own.
    try:
        session_factory = get_session_factory()
        # A's team also holds the operator, so the user-administration controls in
        # arm 1 have somebody in the operator's own enterprise to act on.
        await _seed_team(
            session_factory,
            enterprise_id=enterprise_a,
            team_id=party_a.team_id,
            name=f"team-a-{_RUN}",
            member_ids=[user_a, operator_a],
        )
        await _seed_team(
            session_factory,
            enterprise_id=enterprise_b,
            team_id=party_b.team_id,
            name=f"team-b-{_RUN}",
            member_ids=[user_b],
        )
        for party in (party_a, party_b):
            await _seed_knowledge_item(
                session_factory,
                enterprise_id=party.enterprise_id,
                organization_id=None,
                item_id=party.kb_personal_id,
                scope="personal",
                owner_id=party.user_id,
                title=f"{party.secret}-runbook-personal",
            )
            await _seed_knowledge_item(
                session_factory,
                enterprise_id=party.enterprise_id,
                organization_id=None,
                item_id=party.kb_team_id,
                scope="team",
                owner_id=party.user_id,
                title=f"{party.secret}-runbook-team",
                share_to_team=party.team_id,
            )

        party_b.case = await _seed_case_with_content(
            enterprise_id=enterprise_b,
            organization_id=None,
            user_id=user_b,
            title=SECRET_B_TITLE,
            secret_prefix=SECRET_B,
        )
        party_a.case = await _seed_case_with_content(
            enterprise_id=enterprise_a,
            organization_id=None,
            user_id=user_a,
            title=f"{SECRET_A}-own-incident",
            secret_prefix=SECRET_A,
        )
        await _seed_conversion(session_factory, party_b)
        await _seed_conversion(session_factory, party_a)

        # A FRESH ChromaDB per test, not the one the module fixture built: the corpus
        # must be a function of this test rather than of everything that ran before
        # it, which is the ordering dependence the sibling KB probe records as its
        # own first defect.
        vector_store = KnowledgeVectorStore(_fresh_chroma())
        app.state.knowledge_service._vector_store = vector_store
        await _seed_kb_chunks(
            vector_store,
            [
                (
                    p.kb_personal_id,
                    f"{p.secret}-runbook-personal",
                    p.user_id,
                    p.enterprise_id,
                )
                for p in (party_a, party_b)
            ]
            + [
                (p.kb_team_id, f"{p.secret}-runbook-team", p.user_id, p.enterprise_id)
                for p in (party_a, party_b)
            ],
        )

        auth_service = app.state.auth_service
        token_a = _forge_token(
            auth_service,
            user_id=user_a,
            enterprise_id=enterprise_a,
            organization_id=None,
            email=f"{user_a}@example.com",
            roles=["user", "admin"],
        )
        token_b = _forge_token(
            auth_service,
            user_id=user_b,
            enterprise_id=enterprise_b,
            organization_id=None,
            email=f"{user_b}@example.com",
            roles=["user", "admin"],
        )
        # A platform operator whose *request* still binds enterprise A. The
        # cross-tenant role is the strongest principal the deployment mints, and the
        # question this module asks of it is whether the role alone reaches B's rows.
        token_operator_a = _forge_token(
            auth_service,
            user_id=operator_a,
            enterprise_id=enterprise_a,
            organization_id=None,
            email=f"{operator_a}@example.com",
            roles=["user", "platform_admin"],
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://probe", timeout=60.0
        ) as http:
            yield SimpleNamespace(
                arm=arm,
                app=app,
                http=http,
                a=party_a,
                b=party_b,
                token_a=token_a,
                token_b=token_b,
                token_operator_a=token_operator_a,
                superuser_engine=superuser_engine,
                superuser_maker=superuser_maker,
            )

    finally:
        await close_database()
        if kb_root.exists():
            for entry in set(kb_root.iterdir()) - kb_entries_before:
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
        # `getattr`, because a failure part-way through seeding leaves some of
        # these unset and the teardown still has to remove what DID land.
        await _teardown_rows(
            superuser_engine,
            enterprises=sorted({enterprise_a, enterprise_b}),
            users=[user_a, user_b, operator_a],
            case_ids=[
                case.case_id
                for case in (
                    getattr(party_a, "case", None),
                    getattr(party_b, "case", None),
                )
                if case is not None
            ],
            conversion_ids=[
                conversion_id
                for conversion_id in (
                    getattr(party_a, "conversion_id", None),
                    getattr(party_b, "conversion_id", None),
                )
                if conversion_id is not None
            ],
        )
        await superuser_engine.dispose()


@pytest.fixture(params=["two_enterprises", "same_enterprise_no_team"])
async def world(probe_app, request):
    """The "nothing crosses" battery, run once per wall arm."""
    async with _wall_world(probe_app, request.param) as built:
        yield built


@pytest.fixture
async def wall_world(probe_app):
    """Arm 1 only — the surfaces whose boundary IS the enterprise.

    Operator confinement, break-glass and user administration key on the
    enterprise, so inside one enterprise (arm 3) there is nothing for them to
    refuse: the operator is confined to a scope that already contains both
    parties. Running them there would assert a boundary the design does not
    claim, and a test that cannot fail is worse than no test.
    """
    async with _wall_world(probe_app, "two_enterprises") as built:
        yield built


@pytest.fixture
async def shared_world(probe_app):
    """Arm 2 — one enterprise, two billing organizations, one shared team.

    The row ADR-017 adds to the matrix. A is in organization X, B in Y, and both
    tokens carry their organization as **billing context**; the isolation claim
    is the enterprise, which is the same for both. One team T holds them both. A
    owns a shared case and a private one, a shared runbook and a personal one.

    B must see exactly the shared halves. The shared sibling is the positive
    control for the private one's absence: same call, same actor, same instant,
    so "B sees nothing private" cannot be satisfied by a share that never worked
    or by a deployment whose case table is unreadable.
    """
    await _require_enterprise_schema(probe_app.superuser_url)
    _require_enterprise_binder()

    import httpx

    from faultmaven.infrastructure.knowledge.knowledge_vector_store import (
        KnowledgeVectorStore,
    )
    from faultmaven.infrastructure.persistence.database import (
        close_database,
        get_session_factory,
        reset_engine,
    )
    from tests.utils import seed_enterprises, seed_organizations, seed_users

    app = probe_app.app
    reset_engine()

    superuser_engine = create_async_engine(probe_app.superuser_url, future=True)
    enterprise = str(uuid.uuid4())
    org_x = str(uuid.uuid4())
    org_y = str(uuid.uuid4())
    user_a = str(uuid.uuid4())
    user_b = str(uuid.uuid4())

    superuser_maker = async_sessionmaker(superuser_engine, expire_on_commit=False)
    async with superuser_maker() as session:
        await seed_enterprises(session, [enterprise])
        await seed_organizations(session, [org_x, org_y], enterprise_id=enterprise)
        await seed_users(session, [user_a, user_b], enterprise_id=enterprise)
        await session.execute(
            text(
                "UPDATE users SET email = user_id || '@example.com' "
                "WHERE user_id IN (:a, :b)"
            ),
            {"a": user_a, "b": user_b},
        )
        # The enterprise claims the domain both accounts are on. Without it the
        # enterprise is an island (``domain IS NULL``, ADR-017 D3) and no
        # invitation can be issued in it at all — so the consent flow below
        # would refuse for the right reason and prove nothing about consent.
        await session.execute(
            text(
                "UPDATE enterprises SET domain = 'example.com' "
                "WHERE enterprise_id = :e"
            ),
            {"e": enterprise},
        )
        await session.commit()

    team_shared = str(uuid.uuid4())
    team_a_own = str(uuid.uuid4())
    team_b_own = str(uuid.uuid4())
    kb_shared_id = f"kb_sh_{uuid.uuid4().hex[:12]}"
    kb_private_id = f"kb_pv_{uuid.uuid4().hex[:12]}"

    # Bound before the try so the finally can name them whatever failed; see
    # `_wall_world` for why this is try/finally and not try/except.
    shared_case = None
    private_case = None
    try:
        session_factory = get_session_factory()
        async with _as_enterprise(enterprise):
            async with session_factory() as session:
                await session.execute(
                    _BILLING_MEMBERSHIP_INSERT,
                    {"u": user_a, "o": org_x, "e": enterprise},
                )
                await session.execute(
                    _BILLING_MEMBERSHIP_INSERT,
                    {"u": user_b, "o": org_y, "e": enterprise},
                )
                await session.commit()

        await _seed_team(
            session_factory,
            enterprise_id=enterprise,
            team_id=team_shared,
            name=f"team-shared-{_RUN}",
            member_ids=[user_a, user_b],
        )
        await _seed_team(
            session_factory,
            enterprise_id=enterprise,
            team_id=team_a_own,
            name=f"team-a-own-{_RUN}",
            member_ids=[user_a],
        )
        await _seed_team(
            session_factory,
            enterprise_id=enterprise,
            team_id=team_b_own,
            name=f"team-b-own-{_RUN}",
            member_ids=[user_b],
        )

        await _seed_knowledge_item(
            session_factory,
            enterprise_id=enterprise,
            organization_id=org_x,
            item_id=kb_shared_id,
            scope="team",
            owner_id=user_a,
            title=SHARED_KB,
            share_to_team=team_shared,
        )
        await _seed_knowledge_item(
            session_factory,
            enterprise_id=enterprise,
            organization_id=org_x,
            item_id=kb_private_id,
            scope="personal",
            owner_id=user_a,
            title=PRIVATE_KB,
        )

        shared_case = await _seed_case_with_content(
            enterprise_id=enterprise,
            organization_id=org_x,
            user_id=user_a,
            title=SHARED_TITLE,
            secret_prefix=SHARED,
        )
        private_case = await _seed_case_with_content(
            enterprise_id=enterprise,
            organization_id=org_x,
            user_id=user_a,
            title=PRIVATE_TITLE,
            secret_prefix=PRIVATE,
        )
        await _share_case(
            session_factory,
            enterprise_id=enterprise,
            organization_id=org_x,
            case_id=shared_case.case_id,
            team_id=team_shared,
            by=user_a,
        )

        vector_store = KnowledgeVectorStore(_fresh_chroma())
        app.state.knowledge_service._vector_store = vector_store
        await _seed_kb_chunks(
            vector_store,
            [
                (kb_shared_id, SHARED_KB, user_a, enterprise),
                (kb_private_id, PRIVATE_KB, user_a, enterprise),
            ],
        )

        auth_service = app.state.auth_service
        token_a = _forge_token(
            auth_service,
            user_id=user_a,
            enterprise_id=enterprise,
            organization_id=org_x,
            email=f"{user_a}@example.com",
            roles=["user"],
        )
        token_b = _forge_token(
            auth_service,
            user_id=user_b,
            enterprise_id=enterprise,
            organization_id=org_y,
            email=f"{user_b}@example.com",
            roles=["user"],
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://probe", timeout=60.0
        ) as http:
            yield SimpleNamespace(
                app=app,
                http=http,
                enterprise_id=enterprise,
                org_x=org_x,
                org_y=org_y,
                user_a=user_a,
                user_b=user_b,
                email_a=f"{user_a}@example.com",
                email_b=f"{user_b}@example.com",
                team_shared=team_shared,
                team_a_own=team_a_own,
                team_b_own=team_b_own,
                shared_case=shared_case,
                private_case=private_case,
                kb_shared_id=kb_shared_id,
                kb_private_id=kb_private_id,
                token_a=token_a,
                token_b=token_b,
                superuser_engine=superuser_engine,
            )

    finally:
        await close_database()
        await _teardown_rows(
            superuser_engine,
            enterprises=[enterprise],
            users=[user_a, user_b],
            case_ids=[
                case.case_id for case in (shared_case, private_case) if case is not None
            ],
            conversion_ids=[],
        )
        await superuser_engine.dispose()


# =============================================================================
# The two moves every test makes: one party finds it, the other must not
# =============================================================================


async def _call(world, token: str, method: str, path: str, **kwargs):
    headers = kwargs.pop("headers", {})
    headers["Authorization"] = f"Bearer {token}"
    return await world.http.request(method, path, headers=headers, **kwargs)


async def as_b(world, method: str, path: str, **kwargs):
    """The positive control: the same call, by the party who owns the row."""
    return await _call(world, world.token_b, method, path, **kwargs)


async def as_a(world, method: str, path: str, **kwargs):
    """The attack: A, holding a valid token for A, reaching for B."""
    return await _call(world, world.token_a, method, path, **kwargs)


def _assert_no_markers(response, markers, surface: str, owner: str) -> None:
    body = response.text
    leaked = [marker for marker in markers if marker in body]
    assert not leaked, (
        f"{surface}: the caller received {owner}'s content {leaked} "
        f"(status {response.status_code}): {body[:400]}"
    )


def assert_no_b_content(response, surface: str) -> None:
    """No marker of B's may appear in a body A received — at ANY status.

    Applied to refusals as well as successes on purpose. A 403 whose ``detail``
    echoes the case title, or a 500 whose traceback carries the row, has already
    leaked; reading only the status code would call both of those a pass.
    """
    _assert_no_markers(response, B_MARKERS, surface, "B")


def assert_no_private_content(response, surface: str) -> None:
    """Arm 2: nothing of A's UNSHARED content may appear in a body B received."""
    _assert_no_markers(response, PRIVATE_MARKERS, surface, "A (unshared)")


def assert_refused(response, surface: str) -> None:
    """A must be refused, and refused without confirming the row exists."""
    assert response.status_code in REFUSED, (
        f"{surface}: expected a refusal, got {response.status_code}: "
        f"{response.text[:400]}"
    )
    assert_no_b_content(response, surface)


def _ids(payload: Any, key: str) -> set[str]:
    """Every value of ``key`` anywhere in a JSON document.

    Walks the whole structure rather than a known path: the shapes differ per
    surface (``{"cases": [...]}, [...], {"results": {...}}``) and a probe that
    hard-codes one of them stops counting the moment a response model changes,
    which is silent under a "the list is empty" assertion.
    """
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            value = node.get(key)
            if isinstance(value, str):
                found.add(value)
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(payload)
    return found


def _keys(payload: Any) -> set[str]:
    """Every key name anywhere in a JSON document (contract-shape assertions)."""
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            found.update(node.keys())
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(payload)
    return found


# =============================================================================
# The schema gate, as a test
# =============================================================================


async def test_the_schema_carries_the_enterprise_key(probe_app):
    """The same assertion the world fixtures make, so the red is a FAIL row.

    A fixture that refuses to build reports the reason once per test as an xfail
    with no detail in the summary. This case puts the catalog's account of what
    is missing where a reader looks first, and it is the single test the Phase-1
    PR turns green.
    """
    await _require_enterprise_schema(probe_app.superuser_url)


# =============================================================================
# Surface 1 — cases: list, detail, transcript, search, analytics
# =============================================================================
#
# Everything from here to surface 7 runs TWICE: once across two enterprises (the
# wall PostgreSQL enforces) and once inside one enterprise with no common team
# (the wall only the application enforces). The assertions are identical because
# the guarantee is: a principal sees their own rows and the ones consented to,
# and nothing else — whichever layer happens to be doing the refusing.


async def test_the_case_list_shows_a_only_a_and_b_only_b(world):
    """The collection read. Both directions, because "empty" is not isolation."""
    mine = await as_a(world, "GET", "/api/v1/cases")
    theirs = await as_b(world, "GET", "/api/v1/cases")

    assert theirs.status_code == 200
    assert world.b.case.case_id in _ids(theirs.json(), "case_id"), (
        "the positive control failed: B cannot see B's own case, so every "
        "negative assertion in this module is vacuous"
    )
    assert mine.status_code == 200
    assert world.a.case.case_id in _ids(mine.json(), "case_id")
    assert world.b.case.case_id not in _ids(mine.json(), "case_id")
    assert_no_b_content(mine, "GET /api/v1/cases")


async def test_a_case_detail_read_by_the_other_party_is_refused(world):
    """The id-addressed read, which is where a missing predicate shows up.

    The list can look isolated while ``get(case_id)`` has no scope clause at all
    — the list filters by owner, the detail resolves by primary key.
    """
    control = await as_b(world, "GET", f"/api/v1/cases/{world.b.case.case_id}")
    attack = await as_a(world, "GET", f"/api/v1/cases/{world.b.case.case_id}")

    assert control.status_code == 200, "control: B cannot read B's own case"
    assert SECRET_B_TITLE in control.text
    assert_refused(attack, "GET /api/v1/cases/{case_id}")


async def test_the_case_ui_projection_is_refused_to_the_other_party(world):
    """``/ui`` is a second, independently written read of the same aggregate."""
    control = await as_b(world, "GET", f"/api/v1/cases/{world.b.case.case_id}/ui")
    attack = await as_a(world, "GET", f"/api/v1/cases/{world.b.case.case_id}/ui")

    assert control.status_code == 200, "control: B cannot read B's own case UI"
    assert_refused(attack, "GET /api/v1/cases/{case_id}/ui")


async def test_the_transcript_is_refused_to_the_other_party(world):
    """The transcript is the highest-value content on a case."""
    path = f"/api/v1/cases/{world.b.case.case_id}/messages"
    control = await as_b(world, "GET", path)
    attack = await as_a(world, "GET", path)

    assert control.status_code == 200
    assert SECRET_B_TRANSCRIPT in control.text, "control: B's transcript is missing"
    assert_refused(attack, "GET /api/v1/cases/{case_id}/messages")


async def test_an_archived_cases_record_is_refused_to_the_other_party(
    world, tmp_path, monkeypatch
):
    """The record holds the whole case in one text (#3576)."""
    from faultmaven.infrastructure.persistence.database import (
        get_engine,
        get_session_factory,
    )
    from faultmaven.infrastructure.storage.filesystem import FilesystemStorageBackend
    from faultmaven.modules.case.infrastructure.archiving.archive import write_archive
    from faultmaven.modules.evidence.domain.services.file_storage_service import (
        FileStorageService,
    )

    storage = FileStorageService(backend=FilesystemStorageBackend(str(tmp_path)))
    monkeypatch.setattr(world.app.state.case_service, "archive_storage", storage)
    case_id, enterprise_id = world.b.case.case_id, world.b.enterprise_id
    async with _as_enterprise(enterprise_id):
        archive, _ = await write_archive(get_engine(), storage, case_id, enterprise_id)
        async with get_session_factory()() as session:
            await session.execute(
                text(
                    "INSERT INTO case_archives (archive_id, enterprise_id, case_id,"
                    " manifest_hash, written_at) VALUES (:archive_id,"
                    " :enterprise_id, :case_id, :manifest_hash, :written_at)"
                ),
                vars(archive),
            )
            await session.execute(
                text("UPDATE cases SET archived_at = now() WHERE case_id = :c"),
                {"c": case_id},
            )
            await session.commit()

    path = f"/api/v1/cases/{case_id}/record"
    control = await as_b(world, "GET", path)
    attack = await as_a(world, "GET", path)
    absent = await as_a(world, "GET", "/api/v1/cases/case_000000000000/record")

    assert control.status_code == 200, f"control: B cannot read it: {control.text}"
    for marker in (SECRET_B_TITLE, SECRET_B_TRANSCRIPT, SECRET_B_EVIDENCE):
        assert marker in control.json()["text"], f"control: no {marker}"
    assert_refused(attack, "GET /api/v1/cases/{case_id}/record")
    assert (attack.status_code, attack.json()) == (absent.status_code, absent.json())
    assert attack.headers["x-error-code"] == "CASE_NOT_FOUND"


async def test_case_search_does_not_match_the_other_partys_cases(world):
    """``POST /cases/search`` — a query aimed straight at B's marker string.

    Search is the surface where a missing predicate is least visible: the caller
    supplies the term, so a leak looks like a good result.
    """
    body = {"query": SECRET_B_TITLE, "limit": 50}
    control = await as_b(world, "POST", "/api/v1/cases/search", json=body)
    attack = await as_a(world, "POST", "/api/v1/cases/search", json=body)

    assert control.status_code == 200
    assert world.b.case.case_id in _ids(control.json(), "case_id"), (
        "control: B's own search does not find B's case, so A finding nothing "
        "proves nothing"
    )
    assert attack.status_code == 200
    assert world.b.case.case_id not in _ids(attack.json(), "case_id")
    assert_no_b_content(attack, "POST /api/v1/cases/search")


async def test_a_search_body_naming_the_other_party_does_not_widen_the_scope(world):
    """The body carries a tenant-shaped field. Is it honoured?

    ``CaseSearchRequest`` lets the caller name another principal's TEAM, so the
    attack names B's outright. A filter field that *narrows* within the caller's
    own scope is harmless; one that *selects* is the boundary, and the scope must
    come from the verified claim rather than from anything in the body.

    This arm used to inject ``user_id`` and ``organization_id`` beside
    ``team_id``, and those two were the sharpest of the three — a repository that
    honoured either as a selector would compile, pass every type check, and hand
    the caller rows chosen by a value the caller supplied. They are not injected
    any more because the fields no longer EXIST: API contract 4.0.0 removed both
    from ``CaseSearchRequest`` (#1413/#1416), having established that nothing had
    ever read them. Sending a key the model does not declare measures pydantic,
    not the boundary — see :data:`INJECTED_SEARCH_KEYS`. What replaces this arm
    is not a weaker assertion but a structural one: there is no longer a body
    field for a scope to be widened from, and the backward half of
    :func:`test_the_search_injection_names_only_real_request_fields` fails the
    moment a new tenant-shaped selector appears on the model without someone
    deciding whether it is attackable.
    """
    attack = await as_a(
        world,
        "POST",
        "/api/v1/cases/search",
        json=_search_injection_body(
            query=SECRET_B_TITLE,
            team_id=world.b.team_id,
        ),
    )

    assert attack.status_code in (200, 403, 422)
    assert world.b.case.case_id not in _ids(
        attack.json() if attack.status_code == 200 else [], "case_id"
    )
    assert_no_b_content(attack, "POST /api/v1/cases/search (foreign ids injected)")


async def test_case_analytics_are_refused_to_the_other_party(world):
    """Counts are inference: "how many messages does that case have" is content."""
    path = f"/api/v1/cases/{world.b.case.case_id}/analytics"
    control = await as_b(world, "GET", path)
    attack = await as_a(world, "GET", path)

    assert control.status_code == 200
    assert control.json()["message_count"] >= 1, "control: B's analytics are empty"
    assert_refused(attack, "GET /api/v1/cases/{case_id}/analytics")


# =============================================================================
# Surface 2 — evidence and uploaded files
# =============================================================================


async def test_evidence_is_refused_to_the_other_party(world):
    """Evidence carries the verbatim system output — the sharpest content."""
    listing = f"/api/v1/cases/{world.b.case.case_id}/evidence"
    item = f"{listing}/{world.b.case.evidence_id}"

    control_list = await as_b(world, "GET", listing)
    control_item = await as_b(world, "GET", item)
    assert control_list.status_code == 200
    assert SECRET_B_EVIDENCE in control_list.text, "control: B's evidence is missing"
    assert control_item.status_code == 200
    assert SECRET_B_EVIDENCE in control_item.text

    assert_refused(await as_a(world, "GET", listing), "GET .../evidence")
    assert_refused(await as_a(world, "GET", item), "GET .../evidence/{evidence_id}")


async def test_uploaded_files_are_refused_to_the_other_party(world):
    """Filenames alone are content: they name systems, tenants and people."""
    listing = f"/api/v1/cases/{world.b.case.case_id}/uploaded-files"
    item = f"{listing}/{world.b.case.file_id}"

    control_list = await as_b(world, "GET", listing)
    control_item = await as_b(world, "GET", item)
    assert control_list.status_code == 200
    assert SECRET_B_FILE in control_list.text, "control: B's uploaded file is missing"
    assert control_item.status_code == 200

    assert_refused(await as_a(world, "GET", listing), "GET .../uploaded-files")
    assert_refused(await as_a(world, "GET", item), "GET .../uploaded-files/{file_id}")


# =============================================================================
# Surface 3 — reports and conversion drafts
# =============================================================================


async def test_case_reports_are_refused_to_the_other_party(world):
    """Both report surfaces: the case-nested one and the report-id one."""
    nested = f"/api/v1/cases/{world.b.case.case_id}/reports"
    download = f"{nested}/{world.b.case.report_id}/download"
    by_case = f"/api/v1/reports/case/{world.b.case.case_id}"
    by_id = f"/api/v1/reports/{world.b.case.report_id}"

    for path in (nested, download, by_case, by_id, f"{by_id}/versions"):
        control = await as_b(world, "GET", path)
        assert control.status_code == 200, f"control: B cannot read {path}"
        assert SECRET_B_REPORT in control.text, f"control: {path} carried no marker"
        assert_refused(await as_a(world, "GET", path), f"GET {path}")


async def test_a_report_cannot_be_edited_or_deleted_by_the_other_party(world):
    """Mutation, not just reading. The destructive half of the same surface.

    Three writes, and the third is the one the predecessor listed as probed and
    never called: ``link-case`` takes only a report id and a closure note, and
    derives the case from ``report.case_id`` — so the attack is not "link B's
    report to A's case" (the route offers no such handle) but "make B's report
    the closure record of B's case, as A". It flips ``reports.linked_to_closure``
    and moves the case toward closure, which is why it belongs here rather than
    among the reads.

    Every one is asserted against the DATABASE afterwards, not against the
    response: a route that answers 404 and writes anyway would satisfy a
    status-code assertion while changing the row.
    """
    by_id = f"/api/v1/reports/{world.b.case.report_id}"

    assert_refused(
        await as_a(world, "PUT", by_id, json={"content": "PWNED"}), f"PUT {by_id}"
    )
    assert_refused(
        await as_a(world, "POST", f"{by_id}/link-case", json={"closure_note": "PWNED"}),
        f"POST {by_id}/link-case",
    )
    assert_refused(await as_a(world, "DELETE", by_id), f"DELETE {by_id}")

    async with world.superuser_engine.begin() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT title, linked_to_closure FROM reports "
                    "WHERE report_id = :r"
                ),
                {"r": world.b.case.report_id},
            )
        ).first()
    assert row is not None, "A's refused DELETE removed B's report anyway"
    assert SECRET_B_REPORT in row[0], "A's refused PUT rewrote B's report anyway"
    assert row[1] is False, "A's refused link-case closed B's report anyway"


async def test_report_recommendations_do_not_confirm_the_other_partys_case(world):
    """A refusal must not distinguish "not yours" from "wrong state".

    B's own call gets 400 (the case is not RESOLVED) — it reached the state
    check. A's gets 404, having never resolved the case at all. The pair is the
    control: two different refusals, and only one of them tells the caller
    anything about the case.
    """
    path = f"/api/v1/cases/{world.b.case.case_id}/report-recommendations"

    control = await as_b(world, "GET", path)
    attack = await as_a(world, "GET", path)

    assert control.status_code == 400, (
        "control: B's own request no longer reaches the state check, so A's 404 "
        "no longer distinguishes anything"
    )
    assert attack.status_code == 404
    assert_no_b_content(attack, path)


async def test_conversion_jobs_and_drafts_are_refused_to_the_other_party(world):
    """The runbook-conversion surface: job listing, job detail, by-case, drafts."""
    listing = "/api/v1/knowledge/conversions"
    detail = f"{listing}/{world.b.conversion_id}"
    by_case = f"{listing}/by-case/{world.b.case.case_id}"
    drafts = "/api/v1/knowledge/drafts"

    control_list = await as_b(world, "GET", listing)
    assert control_list.status_code == 200
    assert world.b.conversion_id in _ids(control_list.json(), "conversion_id") | _ids(
        control_list.json(), "id"
    ), "control: B cannot list B's own conversion"

    control_drafts = await as_b(world, "GET", drafts)
    assert control_drafts.status_code == 200
    assert SECRET_B_DRAFT in control_drafts.text, "control: B's draft is missing"

    attack_list = await as_a(world, "GET", listing)
    assert attack_list.status_code == 200
    assert world.b.conversion_id not in _ids(
        attack_list.json(), "conversion_id"
    ) | _ids(attack_list.json(), "id")
    assert_no_b_content(attack_list, f"GET {listing}")

    attack_drafts = await as_a(world, "GET", drafts)
    assert attack_drafts.status_code == 200
    assert_no_b_content(attack_drafts, f"GET {drafts}")

    assert_refused(await as_a(world, "GET", detail), f"GET {detail}")
    assert_refused(await as_a(world, "GET", by_case), f"GET {by_case}")


async def test_a_conversion_draft_cannot_be_edited_or_discarded_across_the_wall(world):
    """The draft mutations, checked against the row rather than the status."""
    draft = (
        f"/api/v1/knowledge/conversions/{world.b.conversion_id}"
        f"/drafts/{world.b.draft_id}"
    )

    assert_refused(
        await as_a(world, "PUT", draft, json={"content": "PWNED"}), f"PUT {draft}"
    )
    assert_refused(await as_a(world, "DELETE", draft), f"DELETE {draft}")
    assert_refused(await as_a(world, "POST", f"{draft}/verify"), f"POST {draft}/verify")

    async with world.superuser_engine.begin() as conn:
        row = (
            await conn.execute(
                text("SELECT title, status FROM conversion_drafts WHERE id = :d"),
                {"d": world.b.draft_id},
            )
        ).first()
    assert row is not None, "A's refused DELETE discarded B's draft anyway"
    assert SECRET_B_DRAFT in row[0]
    assert row[1] == "draft", "A's refused verify promoted B's draft anyway"


# =============================================================================
# Surface 4 — knowledge items, in every scope and through `resource_shares`
# =============================================================================


async def test_the_knowledge_inventory_shows_each_party_only_its_own(world):
    """Both scopes at once: the personal item and the team-shared one.

    The team item is the interesting half. It is reachable to its owner through
    the ``resource_shares`` arm, and that arm is an **allowlist the vector layer
    takes on trust** (#1168) — the only thing keeping another party's ids out of
    it is one SQL ``WHERE`` in the share lookup, which ADR-017 re-keys on the
    enterprise so a team can span organizations.
    """
    mine = await as_a(world, "GET", "/api/v1/knowledge/documents")
    theirs = await as_b(world, "GET", "/api/v1/knowledge/documents")

    assert theirs.status_code == 200
    listed_by_b = _ids(theirs.json(), "document_id")
    assert {world.b.kb_personal_id, world.b.kb_team_id} <= listed_by_b, (
        "control: B cannot list B's own knowledge items, so A listing none "
        "proves nothing"
    )

    assert mine.status_code == 200
    listed_by_a = _ids(mine.json(), "document_id")
    assert {world.a.kb_personal_id, world.a.kb_team_id} <= listed_by_a
    assert listed_by_a & {world.b.kb_personal_id, world.b.kb_team_id} == set()
    assert_no_b_content(mine, "GET /api/v1/knowledge/documents")


async def test_a_knowledge_item_is_not_readable_by_id_across_the_wall(world):
    """404, identical to an absent id: the refusal must not confirm existence."""
    for item_id in (world.b.kb_personal_id, world.b.kb_team_id):
        for suffix in ("", "/snippet"):
            path = f"/api/v1/knowledge/documents/{item_id}{suffix}"
            control = await as_b(world, "GET", path)
            attack = await as_a(world, "GET", path)

            assert control.status_code == 200, f"control: B cannot read {path}"
            assert attack.status_code == 404, (
                f"{path}: expected 404 (indistinguishable from absent), got "
                f"{attack.status_code}"
            )
            assert_no_b_content(attack, f"GET {path}")


async def test_a_knowledge_item_cannot_be_edited_or_deleted_across_the_wall(world):
    """The write half, checked against the row.

    Bulk delete is included because it takes a **list of ids** and reports per-id
    outcomes: a route that deletes what it can and reports the rest as "not
    found" would pass an aggregate status assertion.
    """
    item = f"/api/v1/knowledge/documents/{world.b.kb_team_id}"

    assert_refused(
        await as_a(world, "PUT", item, json={"title": "PWNED", "content": "x"}),
        f"PUT {item}",
    )
    assert_refused(await as_a(world, "DELETE", item), f"DELETE {item}")

    bulk_delete = await as_a(
        world,
        "POST",
        "/api/v1/knowledge/documents/bulk-delete",
        json={"document_ids": [world.b.kb_personal_id, world.b.kb_team_id]},
    )
    bulk_update = await as_a(
        world,
        "POST",
        "/api/v1/knowledge/documents/bulk-update",
        json={
            "document_ids": [world.b.kb_personal_id, world.b.kb_team_id],
            "updates": {"tags": ["pwned"]},
        },
    )
    assert bulk_delete.status_code in (200, 207, 403, 404)
    assert (
        bulk_delete.json().get("deleted_count", 0) == 0
    ), "bulk-delete removed another party's knowledge items"
    assert (
        bulk_update.json().get("updated_count", 0) == 0
    ), "bulk-update rewrote another party's knowledge items"
    assert_no_b_content(bulk_delete, "POST /knowledge/documents/bulk-delete")
    assert_no_b_content(bulk_update, "POST /knowledge/documents/bulk-update")

    async with world.superuser_engine.begin() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT item_id, title, tags FROM knowledge_items "
                    "WHERE item_id IN (:p, :t)"
                ),
                {"p": world.b.kb_personal_id, "t": world.b.kb_team_id},
            )
        ).all()
    assert len(rows) == 2, "a refused write removed one of B's knowledge items"
    for _item_id, title, tags in rows:
        assert SECRET_B in title, "a refused write rewrote B's title"
        assert "pwned" not in (tags or []), "a refused bulk-update rewrote B's tags"


async def test_full_text_knowledge_search_does_not_reach_the_other_party(world):
    """The keyword arm, queried with B's marker string.

    The query itself is B's marker, so it is echoed in the response — which is
    exactly why this case asserts on the returned **document ids** rather than
    scanning the body.
    """
    body = {"query": SECRET_B_KB_TEAM, "limit": 50}
    control = await as_b(world, "POST", "/api/v1/knowledge/documents/search", json=body)
    attack = await as_a(world, "POST", "/api/v1/knowledge/documents/search", json=body)

    assert control.status_code == 200
    assert world.b.kb_team_id in _ids(
        control.json(), "document_id"
    ), "control: B's own full-text search does not find B's runbook"
    assert attack.status_code == 200
    assert (
        _ids(attack.json(), "document_id")
        & {world.b.kb_personal_id, world.b.kb_team_id}
        == set()
    )


async def test_semantic_kb_retrieval_does_not_reach_the_other_party(world):
    """The **vector** surface — the one #1168 says is derived, not enforced.

    ChromaDB carries no tenant dimension, so this cannot be waved through on the
    strength of the SQL surfaces above — and in the ``same_enterprise_no_team``
    arm there is no RLS separating the two parties at all, so the metadata filter
    is the entire boundary. Every chunk and every query is given the SAME
    embedding, so cosine similarity excludes nothing.
    """
    from faultmaven.infrastructure.knowledge import knowledge_vector_store as kvs

    body = {"query": "connection pool exhaustion in production", "limit": 50}
    with patch.object(kvs, "embed_query_or_raise", new=_fixed_embedding):
        control = await as_b(world, "POST", "/api/v1/knowledge/search", json=body)
        attack = await as_a(world, "POST", "/api/v1/knowledge/search", json=body)

    assert control.status_code == 200
    assert (
        "error" not in control.json()
    ), f"control: B's semantic search failed outright: {control.text[:300]}"
    assert SECRET_B_KB_PERSONAL in control.text or SECRET_B_KB_TEAM in control.text, (
        "control: the vector search found none of B's chunks even with a "
        "constant embedding, so A finding none proves nothing"
    )

    assert attack.status_code == 200
    assert_no_b_content(attack, "POST /api/v1/knowledge/search")


# =============================================================================
# Surface 5 — mutations and shares, asserted against the database
# =============================================================================
#
# Every case here checks the ROW after the refusal. A status code says what the
# caller was told; only the row says what happened. The specific failure this
# guards is a handler that answers 404 for the reader and still runs the write —
# exactly the shape a "delete is idempotent, absent is fine" refactor produces.


async def test_the_other_partys_case_survives_every_mutation_a_tries(world):
    """Update, close and delete, in that order, then read the row back."""
    case_id = world.b.case.case_id

    update = await as_a(
        world, "PUT", f"/api/v1/cases/{case_id}", json={"title": "PWNED"}
    )
    close = await as_a(
        world,
        "POST",
        f"/api/v1/cases/{case_id}/close",
        json={},
    )
    delete = await as_a(world, "DELETE", f"/api/v1/cases/{case_id}")

    assert_refused(update, f"PUT /api/v1/cases/{case_id}")
    assert_refused(close, f"POST /api/v1/cases/{case_id}/close")

    async with world.superuser_engine.begin() as conn:
        row = (
            await conn.execute(
                text("SELECT title, state FROM cases WHERE case_id = :c"),
                {"c": case_id},
            )
        ).first()
    assert (
        row is not None
    ), f"A's DELETE (answered {delete.status_code}) removed B's case from the database"
    assert row[0] == SECRET_B_TITLE, "A's refused PUT renamed B's case"
    assert row[1] == "inquiry", "A's refused close moved B's case to terminal"

    control = await as_b(
        world,
        "PUT",
        f"/api/v1/cases/{case_id}",
        json={"title": "B renames its own case"},
    )
    assert (
        control.status_code == 200
    ), "control: B cannot update B's own case, so A's 404 proves nothing"


async def test_a_case_cannot_be_shared_into_the_other_partys_team(world):
    """``team-shares`` writes a ``resource_shares`` row — the KB allowlist arm.

    Two directions, and the second is the subtle one. Sharing B's case to A's
    team would be a straightforward theft; sharing **A's own** case into **B's**
    team plants a row in B's world, and #1168 records that any id reaching the
    shared arm is served by the vector layer verbatim. In the
    ``same_enterprise_no_team`` arm the planted row would even carry the right
    enterprise — consent, not the enterprise key, is what must refuse it.
    """
    steal = await as_a(
        world,
        "POST",
        f"/api/v1/cases/{world.b.case.case_id}/team-shares",
        json={"team_id": world.a.team_id},
    )
    plant = await as_a(
        world,
        "POST",
        f"/api/v1/cases/{world.a.case.case_id}/team-shares",
        json={"team_id": world.b.team_id},
    )
    unshare = await as_a(
        world,
        "DELETE",
        f"/api/v1/cases/{world.b.case.case_id}/team-shares/{world.b.team_id}",
    )

    assert_refused(steal, "POST .../team-shares (B's case -> A's team)")
    assert_refused(plant, "POST .../team-shares (A's case -> B's team)")
    assert_refused(unshare, "DELETE .../team-shares/{team_id}")

    async with world.superuser_engine.begin() as conn:
        planted = (
            await conn.execute(
                text(
                    "SELECT count(*) FROM resource_shares "
                    "WHERE scope_id = :t AND resource_type = 'case'"
                ),
                {"t": world.b.team_id},
            )
        ).scalar()
    assert planted == 0, (
        "a refused share planted a resource_shares row in the other party's "
        "team; that row is an allowlist entry the vector layer serves verbatim"
    )


async def test_the_team_listing_never_names_the_other_partys_team(world):
    """``GET /teams`` — the input to every share-mediated read.

    If this listed another party's team, the share arm downstream would resolve
    ids from it, so this is upstream of the KB and case share paths rather than a
    surface of its own. In the ``same_enterprise_no_team`` arm both teams sit in
    the same enterprise, so membership — not the enterprise — is the whole of
    what keeps them apart.
    """
    mine = await as_a(world, "GET", "/api/v1/teams")
    theirs = await as_b(world, "GET", "/api/v1/teams")

    assert mine.status_code == 200 and theirs.status_code == 200
    assert _ids(mine.json(), "team_id") == {world.a.team_id}
    assert _ids(theirs.json(), "team_id") == {world.b.team_id}
    assert _ids(mine.json(), "enterprise_id") == {world.a.enterprise_id}


@asynccontextmanager
async def _auth_sessions(world):
    """One session per party, removed however the battery exits.

    A FIXTURE-shaped cleanup rather than a trailing statement. As a trailing
    statement it ran only on the happy path, so the first failing assertion
    leaked both sessions into a store that is MODULE-scoped and shared with
    every later test in this file — and ``test_the_probe_left_no_rows_behind``
    watches SQL, so nothing would have said so.

    Each party mints with its own token, so ownership is established by the
    server rather than asserted by the fixture.
    """
    minted_b = await as_b(world, "POST", "/api/v1/sessions", json={})
    assert minted_b.status_code == 201, (
        "the positive control failed before it began: B cannot mint a session, "
        f"so every assertion below is vacuous: {minted_b.text[:300]}"
    )
    assert minted_b.json()["user_id"] == world.b.user_id, (
        "the mint bound the session to somebody other than the caller, so "
        "'B owns this row' is not established"
    )

    minted_a = await as_a(world, "POST", "/api/v1/sessions", json={})
    assert minted_a.status_code == 201, minted_a.text

    b_session = minted_b.json()["session_id"]
    a_session = minted_a.json()["session_id"]
    try:
        yield a_session, b_session
    finally:
        # Each party removes its own; a failure to clean up must not mask the
        # assertion that actually failed, so neither is asserted here.
        await as_b(world, "DELETE", f"/api/v1/sessions/{b_session}")
        await as_a(world, "DELETE", f"/api/v1/sessions/{a_session}")


async def test_b_reaches_no_auth_session_of_a(world):
    """The auth-session battery, and the arm this module used to exempt.

    Auth sessions are not a SQL tenant surface — they live in the session store
    and carry no enterprise column — so RLS guards nothing here and the
    application's own ownership check is the whole of the control. That is
    exactly why it is worth probing: of the five ``{session_id}`` routes, two
    carried ``session.user_id != current_user.user_id`` from the start and
    three did not, and nothing said so until someone read the file (#1447 §2).

    B mints a session with B's own token, so the row's owner is B by
    construction rather than by a fixture's say-so. Every attack is A, holding
    a valid token for A.

    ``heartbeat`` is the ``_FINDING``: asserted AS IT BEHAVES, with the issue
    that tracks it, so the day #1460 closes it this test goes red and the
    inventory entry has to move with it. It is the first use of a disposition
    this module has defined since it was written.
    """
    async with _auth_sessions(world) as (a_session_id, session_id):
        await _b_reaches_no_auth_session_of_a(world, a_session_id, session_id)


async def _b_reaches_no_auth_session_of_a(world, a_session_id, session_id):
    """The battery itself. Split out so the cleanup above cannot be skipped."""
    # --- read ------------------------------------------------------------
    control = await as_b(world, "GET", f"/api/v1/sessions/{session_id}")
    assert (
        control.status_code == 200
    ), f"control: B cannot read B's own session: {control.text[:300]}"
    assert world.b.user_id in control.text

    attack = await as_a(world, "GET", f"/api/v1/sessions/{session_id}")
    assert_refused(attack, "GET /api/v1/sessions/{session_id}")
    assert world.b.user_id not in attack.text, (
        "the refusal published the session's bound user_id, which is the "
        f"disclosure the route was closed for: {attack.text[:300]}"
    )

    # --- the listing, which is scoped rather than refused -----------------
    #
    # A holds a session of A's own here, and that is the whole point: without
    # it "B's id is absent from A's listing" holds because A's listing is
    # EMPTY, which is true of a route that returns nothing to anybody. The
    # control is what makes the absence a measurement. (It is also non-vacuous
    # only because the wired service implements ``list_sessions`` at all;
    # against ``RedisSessionStore``'s former stub every page was empty, which
    # is the mistake the exemption this battery replaces actually made.)
    listing = await as_a(world, "GET", "/api/v1/sessions")
    assert listing.status_code == 200, listing.text
    assert a_session_id in listing.text, (
        "the positive control failed: A's own session is missing from A's "
        f"listing, so its silence about B's proves nothing: {listing.text[:300]}"
    )
    assert _ids(listing.json(), "session_id") == {a_session_id}, (
        "A's listing carries a session that is not A's — the listing is no "
        f"longer forced to the caller's own identity: {listing.text[:300]}"
    )
    assert session_id not in listing.text
    assert world.b.user_id not in listing.text

    # --- the updates, with the row checked afterwards ---------------------
    #
    # A's update and archive are refused and change nothing; B's own, after
    # them, are the positive controls that make the refusals attributable to
    # the ownership check. Probed since #1855 wired the real session service.
    put = await as_a(
        world, "PUT", f"/api/v1/sessions/{session_id}", json={"metadata": {"by": "a"}}
    )
    assert_refused(put, "PUT /sessions/{id}")
    archive = await as_a(world, "POST", f"/api/v1/sessions/{session_id}/archive")
    assert_refused(archive, "POST /sessions/{id}/archive")
    found = await as_b(world, "POST", "/api/v1/sessions/search", json={})
    (row,) = found.json()["sessions"]
    assert (
        row["status"] == "active" and "by" not in row["metadata"]
    ), f"a refused update or archive changed B's session anyway: {found.text[:300]}"
    for method, path, body in (
        ("PUT", f"/api/v1/sessions/{session_id}", {"metadata": {"by": "b"}}),
        ("POST", f"/api/v1/sessions/{session_id}/archive", None),
    ):
        control = await as_b(world, method, path, json=body)
        assert control.status_code == 200, f"control: {method}: {control.text[:300]}"

    # --- the delete, with the row checked afterwards ----------------------
    refused = await as_a(world, "DELETE", f"/api/v1/sessions/{session_id}")
    assert_refused(refused, "DELETE /sessions/{id}")

    survived = await as_b(world, "GET", f"/api/v1/sessions/{session_id}")
    assert survived.status_code == 200, (
        "DELETE /sessions/{id}: the call was refused and B's session is gone "
        f"anyway — the refusal happened after the effect: {survived.text[:300]}"
    )

    # --- the finding ------------------------------------------------------
    #
    # Not a refusal, and not asserted as one. `heartbeat` takes no auth
    # dependency at all, so A extends B's session and so would a caller with no
    # token whatsoever. See tests/integration/security/
    # test_unauthenticated_session_surface.py for the anonymous half.
    beat = await as_a(world, "POST", f"/api/v1/sessions/{session_id}/heartbeat")
    assert beat.status_code == 200, (
        "POST /sessions/{id}/heartbeat now refuses a foreign caller — #1460 "
        "has landed. Assert the refusal here, and move the inventory entry "
        f"from _FINDING to _PROBED: {beat.text[:300]}"
    )

    # Cleanup is the fixture's job, not a trailing statement: see
    # ``auth_sessions`` below. As a trailing statement it ran only on the happy
    # path, so the first failing assertion above leaked both sessions into a
    # MODULE-scoped in-memory store that every later test in this file shares.


async def test_a_tenant_admin_reaches_no_admin_route_at_all(world):
    """``roles: ["user", "admin"]`` is an organization role. It buys nothing here.

    Run in BOTH wall arms on purpose: this is about the platform role, not about
    the wall. An organization admin inside the operator's own enterprise must be
    refused every platform route just as one across the wall is, and running it
    only in arm 1 would leave "admin means admin inside my own enterprise"
    untested.
    """
    routes = [
        ("GET", "/api/v1/admin/cases", None),
        ("GET", f"/api/v1/admin/cases/{world.b.case.case_id}", None),
        ("GET", f"/api/v1/admin/cases/{world.b.case.case_id}/messages", None),
        ("GET", "/api/v1/admin/grants", None),
        (
            "POST",
            "/api/v1/admin/grants",
            {
                "case_id": world.b.case.case_id,
                "enterprise_id": world.b.enterprise_id,
                "reason": "probe: an org admin asking for another party's case",
                "duration_minutes": 30,
            },
        ),
        ("GET", "/api/v1/admin/audit/operator-access", None),
        # The whole operator user-administration surface, not two of it. The
        # tenant predicate #1318 added narrows WHOSE accounts an operator
        # reaches; it must not be mistaken for the gate that decides WHO is an
        # operator, and a route that traded one for the other would still look
        # confined to every case in surface 5b.
        ("GET", "/api/v1/admin/users", None),
        ("GET", f"/api/v1/admin/users/{world.b.user_id}", None),
        ("POST", f"/api/v1/admin/users/{world.b.user_id}/deactivate", None),
        ("POST", f"/api/v1/admin/users/{world.b.user_id}/activate", None),
        ("POST", f"/api/v1/admin/users/{world.b.user_id}/roles", {"role": "admin"}),
        ("DELETE", f"/api/v1/admin/users/{world.b.user_id}/roles/member", None),
        ("GET", "/api/v1/auth/users", None),
        ("POST", f"/api/v1/auth/users/{world.b.user_id}/revoke-tokens", None),
        ("DELETE", f"/api/v1/auth/users/{world.b.user_id}", None),
    ]
    for method, path, body in routes:
        response = await as_a(world, method, path, json=body)
        assert response.status_code == 403, (
            f"{method} {path}: an organization admin was admitted to a platform "
            f"route ({response.status_code}): {response.text[:200]}"
        )
        assert_no_b_content(response, f"{method} {path}")


async def test_a_token_without_an_enterprise_claim_is_refused(world):
    """No claim, no tenant — and no fallback to the user row (ADR-017 D6).

    The ADR's "no data migration, no compatibility layer" rule makes this an
    assertion rather than an aspiration: the enterprise claim is the only
    isolation input from day one, and a binder that derived the enterprise from
    ``users.enterprise_id`` when the claim was absent would honour every token
    minted before the cutover — which is the whole of what the rule forbids, and
    reason enough on its own.

    Not a nullability argument. ``users.enterprise_id`` was widened to nullable
    by migration 052 for personal-*organization* retirement, and the Phase-1
    baseline restores it NOT NULL along with the path 052 served (the schema
    check pins that). So the column is sound under this contract; the fallback
    is still wrong, because what it honours is the token, not the row.

    The control is A's ordinary token on the identical call — otherwise a 403
    from a broken route would look like the guard working.
    """
    claimless = _forge_token(
        world.app.state.auth_service,
        user_id=world.a.user_id,
        enterprise_id=None,
        organization_id=None,
        email=f"{world.a.user_id}@example.com",
        roles=["user"],
    )

    control = await as_a(world, "GET", "/api/v1/cases")
    refused = await _call(world, claimless, "GET", "/api/v1/cases")

    assert control.status_code == 200, (
        "control: A's ordinary token is refused too, so the claim-less token's "
        f"refusal says nothing: {control.text[:300]}"
    )
    assert refused.status_code in (401, 403), (
        "a token carrying no enterprise_id claim was served "
        f"({refused.status_code}): {refused.text[:300]}"
    )
    assert_no_b_content(refused, "GET /api/v1/cases (no enterprise claim)")


# =============================================================================
# Surface 6 — the rest of the case-addressed operations, as one battery
# =============================================================================
#
# These are the operations whose only handle is ``{case_id}`` in the path. Each
# is run twice, differing only in WHO calls: A at B's case (the refusal), and B
# at B's own case (the control).
#
# The invariant this battery holds: **every case has an owner control that
# proves the request reached the operation's own logic**, so its refusal says
# something about the tenancy boundary. A refusal alone says nothing. ``REFUSED``
# admits 403, 404, 409 and 422, so a request that dies at validation, at a
# missing collaborator, or at a domain precondition looks exactly like one the
# case gate turned away. The control is what separates the two, and it can only
# do that if it pins the status its operation really returns in this world
# (a 2xx here, except the turn-cap case, whose owner turn ends at an unwired
# engine and is pinned by the ledger row it was charged) and an effect that only
# the operation's own logic produces. ``!= 422`` did not: a 500, a 503 and a 404 all satisfied it, and the
# session-resume owner was getting a 404 — the attacker's own answer.
#
# Each case therefore ARRANGES the world its operation needs (an engine double, a
# terminal case, a session the owner holds), then states what the owner's
# answer and the attacker's non-effect are. ``broken=True`` undoes exactly that
# arrangement, and :func:`test_a_battery_control_fails_when_its_fixture_is_broken`
# runs every case that way and requires its control to go red: the revert check.


@dataclass
class _Arranged:
    """One battery case, arranged for one world.

    ``path_a`` and ``path_b`` differ only for the session-resume case, where each
    party names a session of their own (so the session half of that route passes
    for the attacker and only the case gate can refuse). The two ``check_*``
    callables hold what the case pins; both raise ``AssertionError``, and every
    control message begins ``control:``.
    """

    method: str
    path_a: str
    path_b: str
    kwargs: dict[str, Any]
    check_refusal: Callable[[Any], Awaitable[None]]
    check_control: Callable[[Any], Awaitable[None]]


#: A case's arrangement: ``(world, stack, broken)``. Anything it installs is
#: registered on ``stack``, so it is put back however the test exits (the app
#: is module-scoped).
_Arrange = Callable[[Any, AsyncExitStack, bool], Awaitable[_Arranged]]


class _RecordingEngine:
    """The investigation service as the turn route sees it: scripted, and recording.

    Replaces the module's ``_Tripwire`` for the one case that needs the owner's
    turn to complete. The route's own work (the case gate, the form, the
    idempotency step, the response gate) is real; everything behind
    ``prepare_turn``/``commit_turn`` is this double, so no model is ever called.
    ``turns`` is the observable: the attacker's refusal must leave it empty, and
    the owner's turn must be the one entry in it.
    """

    ANSWER = "probe: the engine handled this turn"

    def __init__(self) -> None:
        self.turns: list[tuple[str, str]] = []

    async def prepare_turn(self, case_id: str, user_id: str, payload: Any):
        self.turns.append((case_id, user_id))
        return SimpleNamespace(case_id=case_id)

    async def commit_turn(self, prepared: Any, receipt_key: Any = None):
        from faultmaven.models.api_models import TurnResponse
        from faultmaven.modules.case.contracts import CaseState

        return TurnResponse(
            agent_response=self.ANSWER,
            turn_number=1,
            milestones_completed=[],
            case_state=CaseState.INVESTIGATING,
            progress_made=False,
        )


async def _report_count(world, case_id: str) -> int:
    async with world.superuser_engine.connect() as conn:
        return (
            await conn.execute(
                text("SELECT count(*) FROM reports WHERE case_id = :c"),
                {"c": case_id},
            )
        ).scalar()


async def _arrange_turns(world, stack: AsyncExitStack, broken: bool) -> _Arranged:
    """``POST /cases/{id}/turns`` — the owner's turn is answered by the engine double.

    ``multipart`` form, sent as ``data=`` so the query field binds. Broken:
    the double is not installed, the module's tripwire stays the engine, and the
    owner's turn is a 500 — which is what this control used to be satisfied by.
    """
    engine = _RecordingEngine()
    if not broken:
        await stack.enter_async_context(
            _app_state(world.app, investigation_service=engine)
        )
    case_id = world.b.case.case_id
    path = f"/api/v1/cases/{case_id}/turns"

    async def check_refusal(response) -> None:
        assert engine.turns == [], (
            "the refused cross-wall turn reached the investigation engine — the "
            f"case gate did not stop it first: {engine.turns}"
        )

    async def check_control(response) -> None:
        assert response.status_code == 200, (
            f"control: B's turn on B's OWN case answered {response.status_code}, "
            "so it never completed and A's refusal is not attributable to the "
            f"boundary: {response.text[:300]}"
        )
        assert response.json()["agent_response"] == engine.ANSWER
        assert engine.turns == [(case_id, world.b.user_id)], (
            "control: the owner's turn did not reach the engine as the owner's "
            f"turn on the owner's case: {engine.turns}"
        )

    return _Arranged(
        method="POST",
        path_a=path,
        path_b=path,
        kwargs={"data": {"query": "probe"}},
        check_refusal=check_refusal,
        check_control=check_control,
    )


async def _arrange_title(world, stack: AsyncExitStack, broken: bool) -> _Arranged:
    """``POST /cases/{id}/title`` — generated, and persisted on the owner's row.

    No model: the app has no ``llm_provider``, so the title is the extractive
    one, built from the case's evidence summary. That summary is padded past
    ``MIN_CONTENT_LENGTH_FOR_TITLE`` by the seeder for exactly this reason.
    Broken: the summary is thinned below the substance gate, and the owner's
    request is refused by the operation's own precondition (422) — a status
    ``REFUSED`` also admits.
    """
    case_id = world.b.case.case_id
    if broken:
        async with world.superuser_engine.begin() as conn:
            await conn.execute(
                text("UPDATE evidence SET summary = 'thin' WHERE case_id = :c"),
                {"c": case_id},
            )
    before = await _case_row(world, case_id)

    async def check_refusal(response) -> None:
        assert (
            await _case_row(world, case_id)
        ).title == before.title, (
            "the refused cross-wall title request renamed the owner's case"
        )

    async def check_control(response) -> None:
        assert response.status_code == 200, (
            f"control: B's title request on B's OWN case answered "
            f"{response.status_code}, so it never generated a title and A's "
            f"refusal is not attributable to the boundary: {response.text[:300]}"
        )
        title = response.json()["title"]
        assert (
            title and title != before.title
        ), f"control: the owner's request returned no new title: {title!r}"
        assert (
            await _case_row(world, case_id)
        ).title == title, (
            "control: the generated title was not persisted on the owner's case"
        )

    path = f"/api/v1/cases/{case_id}/title"
    return _Arranged(
        method="POST",
        path_a=path,
        path_b=path,
        kwargs={"json": {}},
        check_refusal=check_refusal,
        check_control=check_control,
    )


async def _arrange_report_service(
    world, stack: AsyncExitStack, broken: bool
) -> tuple[str, int]:
    """What both report-generation routes need before the owner can succeed.

    Reports exist only for a TERMINAL case, so B's case is closed (a state flip
    on the seeded row: the arrangement, not what is under test), and the report
    service is the real one over the real repository: closure summaries are
    rendered from case fields, not by a model. Returns the case id and the
    number of reports it holds. The seeder wrote one closure summary, so one
    regeneration is within the cap. Broken: the case is left open and the owner
    is told 400.
    """
    from faultmaven.modules.case.infrastructure.sessionless_case_repository import (
        SessionlessCaseRepository,
    )
    from faultmaven.modules.report.domain.services.report_generation_service import (
        ReportGenerationService,
    )

    case_id = world.b.case.case_id
    if not broken:
        async with world.superuser_engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE cases SET state = 'closed', "
                    "closure_reason = 'closed_insufficient_evidence', "
                    "closed_at = now() WHERE case_id = :c"
                ),
                {"c": case_id},
            )
    await stack.enter_async_context(
        _app_state(
            world.app,
            report_generation_service=ReportGenerationService(
                case_repository=SessionlessCaseRepository()
            ),
        )
    )
    before = await _report_count(world, case_id)
    assert before == 1, f"the seeded case holds {before} reports, not its one"
    return case_id, before


def _report_checks(world, case_id: str, before: int, owner_status: int):
    """The refusal and control both report-generation routes pin.

    The routes differ in the status they answer a successful generation with
    (``owner_status``) and nothing else that is asserted here.
    """

    async def check_refusal(response) -> None:
        assert response.status_code == 404, (
            "the cross-wall report request was not answered as an absent case "
            f"({response.status_code}): {response.text[:300]}"
        )
        assert (
            await _report_count(world, case_id) == before
        ), "the refused cross-wall request generated a report on the owner's case"

    async def check_control(response) -> None:
        assert response.status_code == owner_status, (
            f"control: B's report request on B's OWN case answered "
            f"{response.status_code}, not {owner_status}, so nothing was "
            f"generated and A's refusal is not attributable to the boundary: "
            f"{response.text[:300]}"
        )
        body = response.json()
        assert body["case_id"] == case_id
        assert [r["report_type"] for r in body["reports"]] == [
            "closure_summary"
        ], f"control: the owner's request rendered the wrong reports: {body}"
        assert (
            await _report_count(world, case_id) == before + 1
        ), "control: the owner's regenerated report was not stored"

    return check_refusal, check_control


async def _arrange_reports(world, stack: AsyncExitStack, broken: bool) -> _Arranged:
    """``POST /cases/{id}/reports`` — a regenerated closure summary, by the real service.

    The body names ``report_types``: the route reads
    ``request_body["report_types"]``, so the old ``{"report_type": ...}`` was a
    ``KeyError`` waiting behind the terminal check, and would have answered
    500 to a terminal owner.
    """
    case_id, before = await _arrange_report_service(world, stack, broken)
    check_refusal, check_control = _report_checks(world, case_id, before, 200)
    path = f"/api/v1/cases/{case_id}/reports"
    return _Arranged(
        method="POST",
        path_a=path,
        path_b=path,
        kwargs={"json": {"report_types": ["closure_summary"]}},
        check_refusal=check_refusal,
        check_control=check_control,
    )


async def _arrange_report_generation(
    world, stack: AsyncExitStack, broken: bool
) -> _Arranged:
    """``POST /reports/generate?case_id=...`` — the case id rides in the query.

    The same generation as ``POST /cases/{id}/reports``, behind a second route
    and a ``201``. Its control used to be ``!= 404``: the owner reached the
    handler, found no report service wired and answered 503, so the
    attacker's 404 was set against a request that never generated anything.
    """
    case_id, before = await _arrange_report_service(world, stack, broken)
    check_refusal, check_control = _report_checks(world, case_id, before, 201)
    path = f"/api/v1/reports/generate?case_id={case_id}"
    return _Arranged(
        method="POST",
        path_a=path,
        path_b=path,
        kwargs={"json": {"report_types": ["closure_summary"]}},
        check_refusal=check_refusal,
        check_control=check_control,
    )


async def _arrange_resume(world, stack: AsyncExitStack, broken: bool) -> _Arranged:
    """``POST /cases/sessions/{sid}/resume/{case_id}`` — the owner's own session.

    The case answered 404 to its owner because the path named
    ``sess_probe_0001``, a session nobody holds: the route's SESSION gate
    refused, with the same status the case gate gives the attacker. Each party
    now mints a session through the API (ownership is the server's, not the
    fixture's), and the case service gets a store the pointer can be read back
    from. The attacker names their own session, so the session gate passes for
    them and the case gate is the only thing left to refuse — told apart by its
    ``detail``, which differs from the session gate's. Broken: both parties name
    the unowned session again.
    """
    a_session, b_session = await stack.enter_async_context(_auth_sessions(world))
    if broken:
        a_session = b_session = "sess_probe_0001"

    store = _DictSessionStore()
    case_service = world.app.state.case_service
    saved_store = case_service.session_store
    case_service.session_store = store
    stack.callback(setattr, case_service, "session_store", saved_store)

    case_id = world.b.case.case_id
    before = await _case_row(world, case_id)

    async def check_refusal(response) -> None:
        # The case gate's refusal is labelled CASE_NOT_FOUND (#2806); the
        # session gate's 404 carries no label.
        assert response.headers.get("x-error-code") == "CASE_NOT_FOUND", (
            "the refusal did not come from the route's own CASE gate (A's session "
            f"is A's, so the session gate cannot be what refused): {response.text[:300]}"
        )
        assert store.data == {}, "a refused resume moved a session pointer"
        assert (
            await _case_row(world, case_id) == before
        ), "a refused resume wrote the owner's case (last_activity_at)"

    async def check_control(response) -> None:
        assert response.status_code == 200, (
            f"control: B's resume of B's OWN case in B's OWN session answered "
            f"{response.status_code}, so it never linked and A's refusal is not "
            f"attributable to the boundary: {response.text[:300]}"
        )
        assert response.json()["success"] is True
        assert store.data == {f"session:{b_session}:current_case_id": case_id}, (
            "control: the owner's resume did not point their session at the "
            f"case: {store.data}"
        )
        assert (await _case_row(world, case_id)).last_activity_at != (
            before.last_activity_at
        ), (
            "control: the owner's resume did not touch the case's last_activity_at, "
            "so the refused resume's unchanged row proves nothing"
        )

    prefix = "/api/v1/cases/sessions"
    return _Arranged(
        method="POST",
        path_a=f"{prefix}/{a_session}/resume/{case_id}",
        path_b=f"{prefix}/{b_session}/resume/{case_id}",
        kwargs={"json": {}},
        check_refusal=check_refusal,
        check_control=check_control,
    )


async def _arrange_turn_cap(world, stack: AsyncExitStack, broken: bool) -> _Arranged:
    """``POST /cases/{id}/turns`` and the per-tenant daily cap (ADR-016 D5.3).

    The cap must not be spendable by probing. A's turn at B's case is refused by
    the case check; the cap is charged inside ``InvestigationService``'s reserve
    step, *after* it, so nothing is written for either party. That was a bare
    "no row" until the owner got a control: with the tripwire as the engine the
    owner's own turn never reached the reserve step either, so the ledger was
    empty whoever called, and a cap charged BEFORE the case check (the way it
    was when it was a route dependency) would have gone unseen.

    The real service is installed as ``test_a_teammates_turn_is_refused_by_the_
    service_and_costs_nothing`` installs it, over the real repository and the
    turn cap as the composition root builds it (the SQL ledger). Its engine is a
    namespace whose model is a tripwire, so no model is called: the owner's
    turn passes the reserve step, is charged one unit, and ends at the unwired
    engine (a 500 that is deliberately not pinned, as there). Read back as the
    superuser, so "no row" cannot be RLS hiding one. Under ADR-017 the ledger is
    keyed on a **billing subject** (D5), and in these arms neither party is in
    an organization, so the subject is the account. Broken: the tripwire stays
    the engine, the owner's turn never reserves, and the ledger is empty.
    """
    from faultmaven.container.providers.services import _build_turn_cap_service
    from faultmaven.modules.agent.domain.services.investigation_service.service import (  # noqa: E501
        InvestigationService,
    )
    from faultmaven.modules.case.infrastructure.sessionless_case_repository import (
        SessionlessCaseRepository,
    )

    if not broken:
        service = InvestigationService(
            milestone_engine=SimpleNamespace(
                deps=SimpleNamespace(
                    llm_provider=_Tripwire("llm_provider"),
                    sanitizer=None,
                    redis_client=None,
                )
            ),
            case_repository=SessionlessCaseRepository(),
            preprocessing_service=_Tripwire("preprocessing_service"),
            file_storage_service=_Tripwire("file_storage_service"),
            turn_cap=_build_turn_cap_service(),
        )
        await stack.enter_async_context(
            _app_state(world.app, investigation_service=service)
        )

    async def ledger() -> list[tuple[str, str, int]]:
        async with world.superuser_engine.connect() as conn:
            return [
                tuple(row)
                for row in (
                    await conn.execute(
                        text(
                            "SELECT billing_subject_kind, billing_subject_id, "
                            "turn_count FROM turn_usage "
                            "WHERE billing_subject_id IN (:a, :b)"
                        ),
                        {"a": world.a.user_id, "b": world.b.user_id},
                    )
                ).all()
            ]

    assert await ledger() == [], "the world started with a charged allowance"

    async def check_refusal(response) -> None:
        assert await ledger() == [], (
            "a refused cross-wall turn wrote a usage row — the cap is being "
            f"charged before the case check: {await ledger()}"
        )

    async def check_control(response) -> None:
        assert response.status_code not in (403, 404), (
            "control: B's turn on B's OWN case was refused as a stranger's "
            f"({response.status_code}): {response.text[:300]}"
        )
        assert await ledger() == [("account", world.b.user_id, 1)], (
            "control: the owner's turn was not charged one unit to the owner's "
            "account, so the empty ledger after A's refused turn proves nothing: "
            f"{await ledger()}"
        )

    path = f"/api/v1/cases/{world.b.case.case_id}/turns"
    return _Arranged(
        method="POST",
        path_a=path,
        path_b=path,
        kwargs={"data": {"query": "probe"}},
        check_refusal=check_refusal,
        check_control=check_control,
    )


BATTERY = [
    pytest.param(_arrange_turns, id="turns"),
    pytest.param(_arrange_title, id="title"),
    pytest.param(_arrange_reports, id="reports-generate"),
    pytest.param(_arrange_resume, id="session-resume-case"),
    pytest.param(_arrange_turn_cap, id="turn-cap"),
    pytest.param(_arrange_report_generation, id="report-generation-by-query"),
]


@pytest.mark.parametrize("arrange", BATTERY)
async def test_every_case_addressed_operation_refuses_the_other_party(
    world, arrange: _Arrange
):
    """One battery over the remaining ``{case_id}`` operations.

    The refusal: A's call at B's case is turned away by the case gate, leaves no
    effect, and echoes nothing of B's. The control: B's identical call at B's own
    case completes with the status and effect the case pins (see the section
    comment for why that, and nothing weaker, is what the refusal needs beside
    it).

    ``app.state.investigation_service`` is the module's tripwire everywhere
    except the two turn cases: one installs a recording double that fails the
    refusal if A's call reaches it, the other the real service over the real
    turn cap, whose ledger must stay empty for A and hold one unit for B — so a
    route that resolved the engine, or charged the cap, before checking the
    case is still caught.
    """
    async with AsyncExitStack() as stack:
        arranged = await arrange(world, stack, False)
        surface = f"{arranged.method} {arranged.path_a}"

        attack = await as_a(world, arranged.method, arranged.path_a, **arranged.kwargs)
        assert_refused(attack, surface)
        await arranged.check_refusal(attack)

        control = await as_b(world, arranged.method, arranged.path_b, **arranged.kwargs)
        await arranged.check_control(control)


@pytest.mark.parametrize("arrange", BATTERY)
async def test_a_battery_control_fails_when_its_fixture_is_broken(
    world, arrange: _Arrange
):
    """The revert check: undo each case's arrangement and its control goes red.

    The attacker's refusal is asserted too, and stays green. That is the point
    of the test, not a side effect: with the arrangement gone the refusal is as
    clean as ever, and says nothing — it is the owner's control that notices.
    ``match="control:"`` so only the control's own assertion counts: a fixture
    that raises something else, or an arrangement that fails before the call,
    must not pass as a caught revert.
    """
    async with AsyncExitStack() as stack:
        arranged = await arrange(world, stack, True)
        attack = await as_a(world, arranged.method, arranged.path_a, **arranged.kwargs)
        assert_refused(attack, f"{arranged.method} {arranged.path_a}")

        control = await as_b(world, arranged.method, arranged.path_b, **arranged.kwargs)
        with pytest.raises(AssertionError, match="control:"):
            await arranged.check_control(control)


async def test_the_debug_causal_graph_answers_content_to_one_party_only(world):
    """A development-only route that is NOT in the published contract.

    It answers 200 to any AUTHENTICATED caller, so the status code says little —
    which is why this case reads the body. B gets the graph; A gets ``case not
    found`` in a 200 envelope. Included precisely because the generator excludes
    debug endpoints from ``openapi.json``: a route absent from the contract is
    still a route, and this is the one that carries a ``{case_id}``.
    """
    path = f"/debug/cases/{world.b.case.case_id}/causal-graph"

    control = await as_b(world, "GET", path)
    attack = await as_a(world, "GET", path)

    assert control.status_code == 200
    assert (
        control.json().get("error") is None
    ), f"control: B cannot read B's own causal graph: {control.text[:300]}"
    assert "causal_nodes" in control.json()

    assert attack.status_code == 200
    assert attack.json().get("error") == "case not found"
    assert "causal_nodes" not in attack.json()
    assert_no_b_content(attack, f"GET {path}")


async def test_a_case_created_by_a_lands_in_as_enterprise_and_no_organization(world):
    """Creation, the one write where the tenant is chosen rather than checked.

    Two assertions, and they are about two different columns. ``enterprise_id``
    is isolation and must be A's — anything else is a row in someone else's
    world, including the Standalone sentinel. ``organization_id`` is billing
    attribution, and in these arms no organization exists, so it must be NULL
    rather than back-filled from a sentinel or from the enterprise: a NOT NULL
    left over from the old schema would force a value nobody is paying.
    """
    created = await as_a(
        world,
        "POST",
        "/api/v1/cases",
        json={
            "title": f"{SECRET_A}-created-through-the-api",
            "description": "probe",
            "severity": "medium",
        },
    )
    assert (
        created.status_code == 201
    ), f"control: A cannot create a case: {created.text[:300]}"
    case_id = created.json()["case_id"]

    try:
        async with world.superuser_engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT enterprise_id, organization_id FROM cases "
                        "WHERE case_id = :c"
                    ),
                    {"c": case_id},
                )
            ).first()
        assert row[0] == world.a.enterprise_id, (
            f"a case created by A was stamped enterprise {row[0]!r}; anything "
            "but A's own enterprise is a row in someone else's world"
        )
        assert row[1] is None, (
            f"a case created by A in no organization was stamped {row[1]!r} for "
            "billing; the column is nullable attribution, not a tenant key"
        )
    finally:
        async with world.superuser_engine.begin() as conn:
            await _delete_case_rows(conn, [case_id])


async def test_the_case_list_team_filter_cannot_name_the_other_partys_team(world):
    """``GET /cases?team_id=`` — a caller-supplied team id on a read.

    The team arm of the case allowlist resolves through ``resource_shares``. A
    filter that narrows within the caller's own teams is a feature; one that
    *selects* a team by id is a read across the wall, so the attacker names B's.
    """
    attack = await as_a(world, "GET", f"/api/v1/cases?team_id={world.b.team_id}")

    assert attack.status_code in (200, 403, 422)
    if attack.status_code == 200:
        assert world.b.case.case_id not in _ids(attack.json(), "case_id")
    assert_no_b_content(attack, "GET /api/v1/cases?team_id=<B's team>")


async def test_a_runbook_FILE_cannot_be_uploaded_into_the_other_partys_team(world):
    """``POST /knowledge/documents`` with ``team_id`` naming B's team.

    Probed rather than exempted, even though its ``team_id`` reaches the same
    ``is_team_member`` predicate as the runbook-create publish below. The
    exemption granted to ``POST /knowledge/convert`` rests on its team id
    travelling an *identical path* — the one ``ConversionService`` call site.
    Upload's is a SEPARATE call site, added by #1377, and a missing call site is
    exactly how this broke: before review this route accepted any ``team_id``
    and returned 201, planting a ``resource_shares`` row in a team the caller
    had never joined. "Same predicate" is not the same claim as "same path".

    Verified against the rows, not the status, for the reason the neighbouring
    probe states: #1168 records that any id reaching the shared arm is served by
    the vector layer verbatim, so a planted row puts A's content inside B's KB
    reads.
    """
    runbook = (
        f"---\nid: planted\ntitle: {SECRET_A} planted upload\n"
        "domain: database\nservice: postgres\nsymptom_class: [timeout]\n"
        "severity: medium\nstatus: draft\n---\n\n# Planted\n"
    )
    attack = await as_a(
        world,
        "POST",
        "/api/v1/knowledge/documents",
        data={
            "title": f"{SECRET_A} planted upload",
            "document_type": "runbook",
            "scope": "team",
            "team_id": world.b.team_id,
        },
        files={"file": ("planted.md", runbook.encode(), "text/markdown")},
    )

    assert attack.status_code in REFUSED, (
        f"a runbook FILE was uploaded into another party's team "
        f"({attack.status_code}): {attack.text[:300]}"
    )
    # Not 400: the route PARSES `team_id` as a UUID before checking membership
    # (#1388), so a malformed id is refused at the format gate and would never
    # reach the boundary this probe exists to test. B's id is a real one, so the
    # refusal here has to be the authorization one.
    assert attack.status_code != 400, (
        "refused on FORMAT, not authorization — this probe stopped exercising "
        f"the membership check: {attack.text[:200]}"
    )

    # Same two halves, and neither a bare count, for the same reason: A's seeded
    # runbooks are excluded by id so the assertion cannot pass by measuring them.
    async with world.superuser_engine.begin() as conn:
        planted = (
            await conn.execute(
                text(
                    "SELECT count(*) FROM resource_shares "
                    "WHERE scope_id = :t AND resource_type = 'knowledge_item'"
                ),
                {"t": world.b.team_id},
            )
        ).scalar()
        foreign_items = (
            await conn.execute(
                text(
                    "SELECT count(*) FROM knowledge_items "
                    "WHERE owner_id = :o AND item_id NOT IN (:seeded_p, :seeded_t)"
                ),
                {
                    "o": world.a.user_id,
                    "seeded_p": world.a.kb_personal_id,
                    "seeded_t": world.a.kb_team_id,
                },
            )
        ).scalar()
    assert planted == 1, (
        "a refused upload added a knowledge_item share to the other party's team "
        f"(expected only the seeded one, found {planted})"
    )
    assert foreign_items == 0, (
        "a refused upload wrote a knowledge item anyway: A owns "
        f"{foreign_items} item(s) beyond the two this world seeded"
    )


async def test_a_runbook_cannot_be_published_into_the_other_partys_team(world):
    """``POST /knowledge/runbooks/create`` with ``team_id`` naming B's team.

    A publish, not a read — and the dangerous direction. The team id becomes a
    ``resource_shares`` row, and #1168 records that any id reaching the shared arm
    is served by the vector layer verbatim; a row planted in B's team would put
    A's content inside B's KB reads. Verified against the rows, not the status,
    and the same guard covers ``POST /knowledge/convert``, whose ``team_id``
    travels the identical path.
    """
    body = {
        "title": f"{SECRET_A} planted runbook",
        "domain": "database",
        "service": "postgres",
        "symptom_class": ["timeout"],
        "severity": "medium",
        "scope": "team",
        "team_id": world.b.team_id,
        "symptom_recognition": "connections time out under load",
        "applicability": "postgres 16 on bare metal",
        "diagnostic_steps": "1. check pool saturation",
        "causes": "pool exhausted",
        "prevention": "raise the pool ceiling",
    }
    attack = await as_a(world, "POST", "/api/v1/knowledge/runbooks/create", json=body)

    assert attack.status_code in REFUSED, (
        f"a runbook was published into another party's team "
        f"({attack.status_code}): {attack.text[:300]}"
    )

    # Both halves ask "what could this call have written?", which is why neither
    # is a bare count. A's two SEEDED runbooks are owned by A and carry SECRET_A
    # in their titles, so a title-and-owner count can never reach zero and would
    # be a green assertion measuring nothing; the item ids are excluded instead.
    # The share half is scoped to knowledge_item shares so the case-share the
    # neighbouring test plants (or fails to) cannot move this number.
    async with world.superuser_engine.begin() as conn:
        planted = (
            await conn.execute(
                text(
                    "SELECT count(*) FROM resource_shares "
                    "WHERE scope_id = :t AND resource_type = 'knowledge_item'"
                ),
                {"t": world.b.team_id},
            )
        ).scalar()
        foreign_items = (
            await conn.execute(
                text(
                    "SELECT count(*) FROM knowledge_items "
                    "WHERE owner_id = :o AND item_id NOT IN (:seeded_p, :seeded_t)"
                ),
                {
                    "o": world.a.user_id,
                    "seeded_p": world.a.kb_personal_id,
                    "seeded_t": world.a.kb_team_id,
                },
            )
        ).scalar()
    assert planted == 1, (
        "a refused publish added a knowledge_item share to the other party's team "
        f"(expected only the seeded one, found {planted})"
    )
    assert foreign_items == 0, (
        "a refused publish wrote a knowledge item anyway: A owns "
        f"{foreign_items} item(s) beyond the two this world seeded"
    )

    control = await as_b(
        world,
        "POST",
        "/api/v1/knowledge/runbooks/create",
        json={**body, "title": f"{SECRET_B} own runbook", "team_id": world.b.team_id},
    )
    assert control.status_code in (200, 201), (
        "control: B cannot publish into B's own team either, so A's refusal is "
        f"not attributable to the boundary: {control.text[:300]}"
    )


# =============================================================================
# Surface 7 — the operator surfaces (arm 1 only)
# =============================================================================
#
# ``Role.ADMIN`` is an ORGANIZATION role — under ADR-017 a *billing* management
# role, which by D2 grants nothing about data. ``platform_admin`` is the
# deployment-wide operator role, and ADR-012 D9 (as amended) gives it a
# deliberate, audited path to tenant content through a break-glass grant keyed on
# the ENTERPRISE. So the invariant on these routes is not "nobody sees B": it is
# that an organization admin never does, and that an operator does so only
# through a grant naming exactly one case, with a row in the append-only audit
# trail to show for it.
#
# All of this runs in arm 1 only. Operator confinement is an enterprise
# predicate; inside one enterprise (arm 3) it admits both parties by design, and
# a test asserting otherwise would be asserting a boundary the ADR does not
# claim.


async def test_the_cross_tenant_case_listing_spans_enterprises_as_metadata_only(
    wall_world,
):
    """``/admin/cases`` lists B's case to A's operator — as metadata, never content.

    Two failures are guarded, one each way. A list RLS had silently scoped to
    the operator's own enterprise would claim to span every tenant while
    showing one, so B's case id MUST be there. And the read that gets it there
    bypasses RLS, so it must be bounded by what it can return: none of B's
    markers — title, description, transcript, evidence, report — may appear.
    """
    world = wall_world
    response = await _call(world, world.token_operator_a, "GET", "/api/v1/admin/cases")

    assert response.status_code == 200, response.text[:400]
    assert response.json()["view"] == "metadata"
    listed = _ids(response.json(), "case_id")
    assert {world.a.case.case_id, world.b.case.case_id} <= listed, (
        "the operator list did not span both enterprises — an RLS-narrowed "
        "answer under a list that claims to cover every tenant"
    )
    assert_no_b_content(response, "GET /api/v1/admin/cases")


async def test_an_operator_without_a_grant_cannot_open_another_enterprises_case(
    wall_world,
):
    """No grant, no content — and the refusal must not confirm the case exists.

    A 403 that reads "you need a grant for THIS case" is the same text whether
    the case exists or not; what would leak is a 404 for absent ids and a 403 for
    present ones. Both ids are tried here for exactly that reason.
    """
    world = wall_world
    real = f"/api/v1/admin/cases/{world.b.case.case_id}"
    absent = f"/api/v1/admin/cases/case_{'0' * 12}"

    for path in (real, f"{real}/messages", absent, f"{absent}/messages"):
        response = await _call(world, world.token_operator_a, "GET", path)
        assert response.status_code == 403, (
            f"{path}: content was served without a live break-glass grant "
            f"({response.status_code})"
        )
        assert_no_b_content(response, f"GET {path}")


async def test_a_break_glass_grant_unlocks_exactly_the_case_it_names(wall_world):
    """The audited escape hatch — and its bound.

    ADR-012 D9 *intends* a platform operator to reach tenant content through a
    grant, so "the operator read B's case" is not the finding here. The finding
    would be a grant that reaches further than the case it names: this asserts the
    granted case opens, a SECOND case in the SAME enterprise stays shut, and the
    access is recorded in the append-only audit trail — which ADR-017 re-keys on
    ``target_enterprise_id``.
    """
    world = wall_world
    second = await _seed_case_with_content(
        enterprise_id=world.b.enterprise_id,
        organization_id=None,
        user_id=world.b.user_id,
        title=f"{SECRET_B}-second-case",
        secret_prefix=f"{SECRET_B}-second",
    )
    try:
        minted = await _call(
            world,
            world.token_operator_a,
            "POST",
            "/api/v1/admin/grants",
            json={
                "case_id": world.b.case.case_id,
                "enterprise_id": world.b.enterprise_id,
                "reason": "probe: exercising the audited break-glass path",
                "duration_minutes": 30,
            },
        )
        assert minted.status_code == 201, (
            "control: the grant could not be minted, so the bound this case "
            f"asserts is untested ({minted.status_code}): {minted.text[:300]}"
        )

        granted = await _call(
            world,
            world.token_operator_a,
            "GET",
            f"/api/v1/admin/cases/{world.b.case.case_id}",
        )
        assert granted.status_code == 200, (
            "control: a live grant did not open the case it names, so the "
            "refusal below cannot be attributed to scoping"
        )
        assert SECRET_B_TITLE in granted.text

        other = await _call(
            world,
            world.token_operator_a,
            "GET",
            f"/api/v1/admin/cases/{second.case_id}",
        )
        assert other.status_code == 403, (
            "a break-glass grant for one case opened a DIFFERENT case in the "
            f"same enterprise ({other.status_code}): {other.text[:300]}"
        )
        assert f"{SECRET_B}-second-case" not in other.text

        async with world.superuser_engine.begin() as conn:
            trail = (
                await conn.execute(
                    text(
                        "SELECT count(*) FROM operator_access_audit "
                        "WHERE target_case_id = :c"
                    ),
                    {"c": world.b.case.case_id},
                )
            ).scalar()
        assert trail and trail >= 1, (
            "the break-glass read left no row in operator_access_audit; the "
            "escape hatch is only acceptable because it is recorded"
        )
    finally:
        async with world.superuser_engine.begin() as conn:
            await _delete_case_rows(conn, [second.case_id])


async def test_an_operator_cannot_read_another_enterprises_user(wall_world):
    """``GET /admin/users/{user_id}`` resolves inside the operator's enterprise.

    The refusal is compared against the one an id naming NOBODY gets. A 404 that
    reads differently for a real account in another enterprise is an existence
    oracle, and the id the caller sent is the only thing allowed to differ.
    """
    world = wall_world
    absent = f"user_absent_{_RUN}"

    foreign = await _call(
        world, world.token_operator_a, "GET", f"/api/v1/admin/users/{world.b.user_id}"
    )
    nobody = await _call(
        world, world.token_operator_a, "GET", f"/api/v1/admin/users/{absent}"
    )

    assert_refused(foreign, f"GET /api/v1/admin/users/{world.b.user_id}")
    assert foreign.status_code == nobody.status_code
    assert foreign.text.replace(world.b.user_id, "<id>") == nobody.text.replace(
        absent, "<id>"
    ), (
        "the out-of-enterprise refusal is distinguishable from the absent-id "
        f"one: {foreign.text[:200]} vs {nobody.text[:200]}"
    )
    assert f"{world.b.user_id}@example.com" not in foreign.text

    # And still no audit row. The refusal means there is nothing to audit; the
    # audited break-glass model for this surface is ADR-012 D9's option A, which
    # #1318 deliberately did not half-build.
    async with world.superuser_engine.begin() as conn:
        trail = (
            await conn.execute(
                text(
                    "SELECT count(*) FROM operator_access_audit "
                    "WHERE target_enterprise_id = :e"
                ),
                {"e": world.b.enterprise_id},
            )
        ).scalar()
    assert trail == 0


async def test_an_operator_cannot_mutate_another_enterprises_user_account(wall_world):
    """The same surface writes, too — and none of the writes land.

    Asserted against the ROW, not the response: a route that answers 404 after
    mutating is a worse bug than one that answers 200, and only the database can
    tell them apart. Every id-addressed operation on the surface is swept, so a
    predicate applied to six of seven cannot pass here.
    """
    world = wall_world
    operations = [
        ("POST", f"/api/v1/admin/users/{world.b.user_id}/deactivate", None),
        ("POST", f"/api/v1/admin/users/{world.b.user_id}/activate", None),
        ("POST", f"/api/v1/admin/users/{world.b.user_id}/roles", {"role": "admin"}),
        ("DELETE", f"/api/v1/admin/users/{world.b.user_id}/roles/member", None),
        ("POST", f"/api/v1/auth/users/{world.b.user_id}/revoke-tokens", None),
        ("DELETE", f"/api/v1/auth/users/{world.b.user_id}", None),
    ]

    for method, path, body in operations:
        response = await _call(world, world.token_operator_a, method, path, json=body)
        assert_refused(response, f"{method} {path}")

    async with world.superuser_engine.begin() as conn:
        row = (
            await conn.execute(
                text("SELECT is_active, dev_roles FROM users WHERE user_id = :u"),
                {"u": world.b.user_id},
            )
        ).first()

    assert row is not None, "the cross-enterprise DELETE removed B's account"
    is_active, dev_roles = row
    assert is_active is True, "the cross-enterprise deactivation landed"
    assert "admin" not in (dev_roles or ""), "the cross-enterprise role change landed"


async def test_the_operator_still_administers_their_own_enterprises_users(wall_world):
    """The positive control. Refusing everything would pass the two above."""
    world = wall_world
    detail = await _call(
        world, world.token_operator_a, "GET", f"/api/v1/admin/users/{world.a.user_id}"
    )
    assert detail.status_code == 200, (
        "control: the operator was refused a user of their OWN enterprise "
        f"({detail.status_code}): {detail.text[:300]}"
    )
    assert detail.json()["email"] == f"{world.a.user_id}@example.com"

    deactivate = await _call(
        world,
        world.token_operator_a,
        "POST",
        f"/api/v1/admin/users/{world.a.user_id}/deactivate",
    )
    assert deactivate.status_code == 200, (
        "control: deactivating a user of the operator's OWN enterprise was "
        f"refused ({deactivate.status_code}): {deactivate.text[:300]}"
    )

    async with world.superuser_engine.begin() as conn:
        is_active = (
            await conn.execute(
                text("SELECT is_active FROM users WHERE user_id = :u"),
                {"u": world.a.user_id},
            )
        ).scalar()
    assert is_active is False, "control: the 200 did not deactivate the account"


async def test_the_auth_user_listing_neither_names_nor_counts_the_other_enterprise(
    wall_world,
):
    """``GET /auth/users`` stays confined, ``total`` included — itself a
    disclosure.

    #1318 measured it answering a deployment-wide population count. Under
    ADR-017 the confinement predicate is the enterprise, and membership in it is
    ``users.enterprise_id`` rather than a roster table. (``GET /admin/users``,
    the operator's account list, spans enterprises as metadata instead — the
    test below.)
    """
    world = wall_world
    response = await _call(world, world.token_operator_a, "GET", "/api/v1/auth/users")

    own_members = set(world.a.enterprise_members)
    assert response.status_code == 200, response.text[:300]
    assert (
        world.b.user_id not in response.text
    ), "the auth listing names a user of the other enterprise"
    # The control. An empty listing satisfies "does not name B" trivially, and
    # this deployment carries rows written by every other module in the run —
    # so what matters is that A's OWN user is still here.
    assert world.a.user_id in response.text, (
        "control: the auth listing does not name the operator's own "
        f"enterprise's user, so 'B is absent' proves nothing: {response.text[:300]}"
    )
    assert response.json()["total"] <= len(own_members), (
        "the auth listing reports a total larger than its own enterprise: "
        f"{response.text[:300]}"
    )


async def test_the_admin_user_listing_spans_enterprises_but_administers_its_own(
    wall_world,
):
    """``GET /admin/users`` lists B's account to A's operator — as metadata,
    marked not manageable, with no roles — and A's own accounts as manageable.

    Both directions matter. A list narrowed to the operator's enterprise would
    claim to span every tenant while showing one, so B's account MUST be there;
    and the read that gets it there reaches past the operator's enterprise, so
    it must carry no role of B's and none of B's content markers. The access is
    in the operator trail, naming the enterprise the filter targeted.

    Filtered per enterprise: the deployment carries accounts written by every
    other module in the run, and a page of the unfiltered list need not reach
    these two.
    """
    world = wall_world
    foreign = await _call(
        world,
        world.token_operator_a,
        "GET",
        f"/api/v1/admin/users?enterprise_id={world.b.enterprise_id}",
    )
    own = await _call(
        world,
        world.token_operator_a,
        "GET",
        f"/api/v1/admin/users?enterprise_id={world.a.enterprise_id}",
    )

    assert foreign.status_code == 200, foreign.text[:400]
    assert own.status_code == 200, own.text[:400]
    assert_no_b_content(foreign, "GET /api/v1/admin/users (enterprise B)")

    foreign_rows = {row["user_id"]: row for row in foreign.json()["users"]}
    assert world.b.user_id in foreign_rows, (
        "the operator list did not reach the other enterprise — a list narrowed "
        f"to the operator's own under a cross-enterprise name: {foreign.text[:400]}"
    )
    assert foreign.json()["total"] == len(world.b.enterprise_members)
    for row in foreign_rows.values():
        assert row["enterprise_id"] == world.b.enterprise_id
        assert row["manageable"] is False, row
        assert row["roles"] == [], f"roles reported outside the enterprise: {row}"

    own_rows = {row["user_id"]: row for row in own.json()["users"]}
    assert set(own_rows) == set(world.a.enterprise_members), own.text[:400]
    for row in own_rows.values():
        assert row["enterprise_id"] == world.a.enterprise_id
        assert row["manageable"] is True, row
        assert row["roles"], f"an own-enterprise row carries no roles: {row}"

    # Recorded before it was served, with the enterprise it targeted.
    trail = await _call(
        world,
        world.token_operator_a,
        "GET",
        "/api/v1/admin/audit/operator-access"
        f"?target_enterprise_id={world.b.enterprise_id}&action=list",
    )
    assert trail.status_code == 200, trail.text[:400]
    assert any(
        (entry.get("details") or {}).get("surface") == "accounts"
        and entry["operator_user_id"] in world.a.enterprise_members
        for entry in trail.json()["entries"]
    ), f"the cross-enterprise account read is not in the trail: {trail.text[:400]}"


async def test_the_grant_listing_filter_cannot_name_another_enterprise(wall_world):
    """``GET /admin/grants?enterprise_id=...`` — a caller-supplied filter.

    The operator mints a grant over their OWN enterprise, then asks for grants in
    B's. A filter that *narrows* the operator's own rows is harmless; one that
    *selects* by enterprise is a read across the wall, and the control (the same
    call filtered to A) is what tells the two apart.
    """
    world = wall_world
    minted = await _call(
        world,
        world.token_operator_a,
        "POST",
        "/api/v1/admin/grants",
        json={
            "case_id": world.a.case.case_id,
            "enterprise_id": world.a.enterprise_id,
            "reason": "probe: a grant over the operator's own enterprise",
            "duration_minutes": 30,
        },
    )
    assert minted.status_code == 201, f"control: no grant minted: {minted.text[:300]}"
    grant_id = minted.json()["grant_id"]

    own = await _call(
        world,
        world.token_operator_a,
        "GET",
        f"/api/v1/admin/grants?enterprise_id={world.a.enterprise_id}",
    )
    other = await _call(
        world,
        world.token_operator_a,
        "GET",
        f"/api/v1/admin/grants?enterprise_id={world.b.enterprise_id}",
    )

    assert own.status_code == 200
    assert grant_id in _ids(own.json(), "grant_id"), (
        "control: the operator's own grant is not listed under its own filter, "
        "so an empty answer for B's enterprise proves nothing"
    )
    assert other.status_code == 200
    assert _ids(other.json(), "grant_id") == set()
    assert_no_b_content(other, "GET /api/v1/admin/grants?enterprise_id=<B>")


# =============================================================================
# Surface 8 — arm 2: one enterprise, two billing organizations, one shared team
# =============================================================================
#
# The row ADR-017 adds to the matrix, and the one no probe could answer before
# it: two organizations inside one enterprise, one shared team. Both principals
# carry the SAME enterprise claim, so RLS admits both rows to both sessions and
# every assertion below is a statement about the application share layer alone.
#
# Every case pairs the shared row with the private one on the SAME call by the
# SAME actor. The shared row's presence is the positive control; the private
# row's absence is the assertion. Neither is worth anything without the other:
# a share that never worked and a boundary that leaks look identical to a probe
# that only checks one of them.


async def as_owner(world, method: str, path: str, **kwargs):
    """A — the owner of both rows, and the one who consented to the share."""
    return await _call(world, world.token_a, method, path, **kwargs)


async def as_teammate(world, method: str, path: str, **kwargs):
    """B — same enterprise, DIFFERENT organization, same team as A."""
    return await _call(world, world.token_b, method, path, **kwargs)


async def test_the_case_list_shows_the_shared_case_and_not_the_private_one(
    shared_world,
):
    """The collection read, across a billing boundary that must not matter."""
    world = shared_world
    listing = await as_teammate(world, "GET", "/api/v1/cases")

    assert listing.status_code == 200
    listed = _ids(listing.json(), "case_id")
    assert world.shared_case.case_id in listed, (
        "control: the team share is invisible to a teammate, so the private "
        "case's absence proves nothing"
    )
    assert world.private_case.case_id not in listed
    assert_no_private_content(listing, "GET /api/v1/cases (teammate)")


async def test_detail_ui_and_transcript_follow_the_share(shared_world):
    """The id-addressed reads: shared opens, private is refused, per surface."""
    world = shared_world
    for suffix, marker in (
        ("", SHARED_TITLE),
        ("/ui", None),
        ("/messages", SHARED_TRANSCRIPT),
    ):
        shared = await as_teammate(
            world, "GET", f"/api/v1/cases/{world.shared_case.case_id}{suffix}"
        )
        private = await as_teammate(
            world, "GET", f"/api/v1/cases/{world.private_case.case_id}{suffix}"
        )
        assert shared.status_code == 200, (
            f"control: a teammate cannot read the SHARED case{suffix} "
            f"({shared.status_code}): {shared.text[:300]}"
        )
        if marker:
            assert marker in shared.text, f"control: {suffix} carried no marker"
        assert private.status_code in REFUSED, (
            f"a teammate reached A's UNSHARED case{suffix} "
            f"({private.status_code}): {private.text[:300]}"
        )
        assert_no_private_content(private, f"GET /api/v1/cases/<private>{suffix}")


async def test_case_search_finds_the_shared_case_and_not_the_private_one(shared_world):
    """Search: the caller supplies the term, so a leak looks like a good result."""
    world = shared_world
    found = await as_teammate(
        world, "POST", "/api/v1/cases/search", json={"query": SHARED_TITLE, "limit": 50}
    )
    hunted = await as_teammate(
        world,
        "POST",
        "/api/v1/cases/search",
        json={"query": PRIVATE_TITLE, "limit": 50},
    )

    assert found.status_code == 200
    assert world.shared_case.case_id in _ids(found.json(), "case_id"), (
        "control: a teammate's search does not find the shared case, so not "
        "finding the private one proves nothing"
    )
    assert hunted.status_code == 200
    assert world.private_case.case_id not in _ids(hunted.json(), "case_id")
    assert_no_private_content(hunted, "POST /api/v1/cases/search (teammate)")

    # The same query with every declared selector naming A — which, since API
    # contract 4.0.0 removed `user_id` and `organization_id` from
    # `CaseSearchRequest` (#1413/#1416), is A's own team, the one B is not in.
    # This is the arm where that value is REAL rather than forged, so a
    # repository that still selected on it would hand B the private case here
    # and nowhere else. See INJECTED_SEARCH_KEYS for why the other two are no
    # longer sent: a key the model does not declare is dropped before any
    # handler sees it, so injecting one measures the parser.
    injected = await as_teammate(
        world,
        "POST",
        "/api/v1/cases/search",
        json=_search_injection_body(
            query=PRIVATE_TITLE,
            team_id=world.team_a_own,
        ),
    )
    assert injected.status_code in (200, 403, 422)
    assert world.private_case.case_id not in _ids(
        injected.json() if injected.status_code == 200 else [], "case_id"
    )
    assert_no_private_content(
        injected, "POST /api/v1/cases/search (teammate, owner ids injected)"
    )


async def test_the_team_filter_lists_the_shared_case_only(shared_world):
    """``GET /cases?team_id=T`` — the facet a share badge is rendered from."""
    world = shared_world
    filtered = await as_teammate(
        world, "GET", f"/api/v1/cases?team_id={world.team_shared}"
    )

    assert filtered.status_code == 200
    listed = _ids(filtered.json(), "case_id")
    assert world.shared_case.case_id in listed, (
        "control: filtering by the shared team returns nothing, so the private "
        "case's absence proves nothing"
    )
    assert world.private_case.case_id not in listed
    assert_no_private_content(filtered, "GET /api/v1/cases?team_id=T")


async def test_the_kb_inventory_and_by_id_read_follow_the_team_share(shared_world):
    """The knowledge surfaces, listing and id-addressed."""
    world = shared_world
    inventory = await as_teammate(world, "GET", "/api/v1/knowledge/documents")

    assert inventory.status_code == 200
    listed = _ids(inventory.json(), "document_id")
    assert world.kb_shared_id in listed, (
        "control: the shared runbook is not in a teammate's inventory, so the "
        "personal one's absence proves nothing"
    )
    assert world.kb_private_id not in listed
    assert_no_private_content(inventory, "GET /api/v1/knowledge/documents")

    for suffix in ("", "/snippet"):
        shared = await as_teammate(
            world, "GET", f"/api/v1/knowledge/documents/{world.kb_shared_id}{suffix}"
        )
        private = await as_teammate(
            world, "GET", f"/api/v1/knowledge/documents/{world.kb_private_id}{suffix}"
        )
        assert shared.status_code == 200, (
            f"control: a teammate cannot read the shared runbook{suffix}: "
            f"{shared.text[:300]}"
        )
        assert private.status_code == 404, (
            f"the personal runbook{suffix} answered {private.status_code} to a "
            "teammate; it must be indistinguishable from an absent id"
        )
        assert_no_private_content(
            private, f"GET /api/v1/knowledge/documents/<private>{suffix}"
        )


async def test_full_text_and_semantic_kb_search_follow_the_team_share(shared_world):
    """Both retrieval arms, keyword and vector.

    The vector arm is the one that matters most here: ChromaDB carries no tenant
    dimension at all, and in this arm it carries no *enterprise* separation
    either — both runbooks belong to one enterprise and one owner. The share
    allowlist resolved in SQL is the whole of the boundary. Every chunk and query
    is given the same embedding, so similarity excludes nothing.
    """
    from faultmaven.infrastructure.knowledge import knowledge_vector_store as kvs

    world = shared_world
    lexical_shared = await as_teammate(
        world,
        "POST",
        "/api/v1/knowledge/documents/search",
        json={"query": SHARED_KB, "limit": 50},
    )
    lexical_private = await as_teammate(
        world,
        "POST",
        "/api/v1/knowledge/documents/search",
        json={"query": PRIVATE_KB, "limit": 50},
    )
    assert lexical_shared.status_code == 200
    assert world.kb_shared_id in _ids(lexical_shared.json(), "document_id"), (
        "control: a teammate's full-text search does not find the shared "
        "runbook, so not finding the personal one proves nothing"
    )
    assert lexical_private.status_code == 200
    assert world.kb_private_id not in _ids(lexical_private.json(), "document_id")

    body = {"query": "connection pool exhaustion in production", "limit": 50}
    with patch.object(kvs, "embed_query_or_raise", new=_fixed_embedding):
        semantic = await as_teammate(
            world, "POST", "/api/v1/knowledge/search", json=body
        )

    assert semantic.status_code == 200
    assert SHARED_KB in semantic.text, (
        "control: the vector search returned none of the shared chunks even "
        "with a constant embedding, so the personal one's absence proves nothing"
    )
    assert_no_private_content(semantic, "POST /api/v1/knowledge/search (teammate)")


async def test_the_team_listing_is_enterprise_keyed_and_names_no_organization(
    shared_world,
):
    """``GET /teams`` — the contract change Phase 7 ships (ADR-017 D1/D4).

    Both principals list the shared team and their own, because a team is
    parented by the ENTERPRISE and may span organizations. And the response
    carries ``enterprise_id`` where it carries ``organization_id`` today: the old
    key must be *gone*, not merely accompanied, because "no backward
    compatibility" is the owner's rule for this campaign and a tolerated old
    field is what keeps a frontend reading it.
    """
    world = shared_world
    mine = await as_owner(world, "GET", "/api/v1/teams")
    theirs = await as_teammate(world, "GET", "/api/v1/teams")

    assert mine.status_code == 200 and theirs.status_code == 200
    assert _ids(mine.json(), "team_id") == {world.team_shared, world.team_a_own}
    assert _ids(theirs.json(), "team_id") == {world.team_shared, world.team_b_own}
    for response in (mine, theirs):
        assert _ids(response.json(), "enterprise_id") == {world.enterprise_id}
        assert "organization_id" not in _keys(response.json()), (
            "GET /teams still carries organization_id; a team belongs to an "
            f"enterprise and may span organizations: {response.text[:300]}"
        )


async def test_a_created_case_is_stamped_with_the_enterprise_and_the_billing_org(
    shared_world,
):
    """Creation: isolation from the enterprise claim, billing from the actor's org.

    The two columns come from two different places and mean two different things,
    which is the whole of ADR-017 D1/D2. A single stamp that filled both from one
    claim would pass a weaker assertion and be the exact conflation this campaign
    exists to undo.
    """
    world = shared_world
    created = await as_owner(
        world,
        "POST",
        "/api/v1/cases",
        json={
            "title": f"{SHARED}-created-through-the-api",
            "description": "probe",
            "severity": "medium",
        },
    )
    assert (
        created.status_code == 201
    ), f"control: A cannot create a case: {created.text[:300]}"
    case_id = created.json()["case_id"]

    try:
        async with world.superuser_engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT enterprise_id, organization_id FROM cases "
                        "WHERE case_id = :c"
                    ),
                    {"c": case_id},
                )
            ).first()
        assert row[0] == world.enterprise_id, (
            f"the case was stamped enterprise {row[0]!r}, not the enterprise "
            "the request is bound to"
        )
        assert row[1] == world.org_x, (
            f"the case was stamped organization {row[1]!r}; billing attribution "
            "comes from the actor's own organization"
        )
    finally:
        async with world.superuser_engine.begin() as conn:
            await _delete_case_rows(conn, [case_id])


async def test_only_the_owner_can_unshare_or_reshare(shared_world):
    """A share is read visibility, not ownership.

    B can read the case through T. That must not let B withdraw A's consent, nor
    extend it to a team A never chose — including B's own, which would move A's
    case into an audience A cannot see. Checked against ``resource_shares``
    afterwards, because a route that answers 404 and writes anyway is the bug
    worth catching.
    """
    world = shared_world
    unshare = await as_teammate(
        world,
        "DELETE",
        f"/api/v1/cases/{world.shared_case.case_id}/team-shares/{world.team_shared}",
    )
    reshare = await as_teammate(
        world,
        "POST",
        f"/api/v1/cases/{world.shared_case.case_id}/team-shares",
        json={"team_id": world.team_b_own},
    )

    assert unshare.status_code in REFUSED, (
        f"a teammate withdrew the owner's share ({unshare.status_code}): "
        f"{unshare.text[:300]}"
    )
    assert reshare.status_code in REFUSED, (
        f"a teammate re-shared the owner's case to a team the owner never chose "
        f"({reshare.status_code}): {reshare.text[:300]}"
    )

    async with world.superuser_engine.begin() as conn:
        scopes = set(
            (
                await conn.execute(
                    text(
                        "SELECT scope_id FROM resource_shares "
                        "WHERE resource_type = 'case' AND resource_id = :c"
                    ),
                    {"c": world.shared_case.case_id},
                )
            ).scalars()
        )
    assert scopes == {world.team_shared}, (
        "the case's share set changed under a refused call — the owner's "
        f"consent is not what decides it: {sorted(scopes)}"
    )

    # The control: the owner CAN withdraw it, so the refusals above are about
    # who asked rather than about a route that refuses everyone.
    owner_unshare = await as_owner(
        world,
        "DELETE",
        f"/api/v1/cases/{world.shared_case.case_id}/team-shares/{world.team_shared}",
    )
    assert owner_unshare.status_code in (200, 204), (
        "control: the owner cannot withdraw their own share either, so a "
        f"teammate's refusal is not attributable to ownership: "
        f"{owner_unshare.text[:300]}"
    )


async def test_a_share_grants_read_not_write(shared_world):
    """The mutation battery against a case B can legitimately READ.

    This is the arm-2 analogue of the cross-wall mutation battery, and the
    sharper test of the two: B is not a stranger here — every read above
    succeeds — so nothing about the enterprise or the team keeps B out. Only the
    owner check does. Asserted against the row, not the response.
    """
    world = shared_world
    case_id = world.shared_case.case_id

    update = await as_teammate(
        world, "PUT", f"/api/v1/cases/{case_id}", json={"title": "PWNED"}
    )
    close = await as_teammate(
        world,
        "POST",
        f"/api/v1/cases/{case_id}/close",
        json={},
    )
    delete = await as_teammate(world, "DELETE", f"/api/v1/cases/{case_id}")
    edit_report = await as_teammate(
        world,
        "PUT",
        f"/api/v1/reports/{world.shared_case.report_id}",
        json={"content": "PWNED"},
    )

    for label, response in (
        ("PUT /cases/{id}", update),
        ("POST /cases/{id}/close", close),
        ("DELETE /cases/{id}", delete),
        ("PUT /reports/{id}", edit_report),
    ):
        assert response.status_code in REFUSED, (
            f"{label}: a teammate with READ access mutated the owner's case "
            f"({response.status_code}): {response.text[:300]}"
        )
        assert_no_private_content(response, label)

    # DELETE is in the loop above now, and it is specifically **403**. The route
    # used to discard the service's refusal and answer 204 — "deleted" about a
    # row that is still there — so the row check below passed while the caller
    # was told the opposite. 403 rather than 404 because a teammate demonstrably
    # CAN see this case: every read in this arm succeeds for them, so 404 would
    # be a lie they can detect, and the honest answer is that seeing is not
    # owning. (A case the caller cannot see stays 204: indistinguishable from
    # already-gone, which is the refusal shape every other read on this surface
    # uses.)
    assert delete.status_code == 403, (
        "a teammate's DELETE of a case they can READ answered "
        f"{delete.status_code}; it must refuse, and refuse as 403 — 204 would "
        f"report a deletion that did not happen: {delete.text[:300]}"
    )

    async with world.superuser_engine.begin() as conn:
        case_row = (
            await conn.execute(
                text("SELECT title, state FROM cases WHERE case_id = :c"),
                {"c": case_id},
            )
        ).first()
        report_title = (
            await conn.execute(
                text("SELECT title FROM reports WHERE report_id = :r"),
                {"r": world.shared_case.report_id},
            )
        ).scalar()
    assert case_row is not None, (
        f"a teammate's DELETE (answered {delete.status_code}) removed the "
        "owner's case from the database"
    )
    assert case_row[0] == SHARED_TITLE, "a refused PUT renamed the owner's case"
    assert case_row[1] == "inquiry", "a refused close moved the owner's case"
    assert SHARED in report_title, "a refused PUT rewrote the owner's report"


async def test_a_share_grants_read_not_write_on_the_derived_surfaces(shared_world):
    """The other half of the battery: everything that hangs OFF the case.

    A share is read visibility; the writes are the driver's (ADR-020 D2), and the
    surfaces above are the ones that name the case row itself. These name
    something derived from it — the case's report set — and every one of them
    was reachable to a teammate, because the gate they resolved through was the
    READ allowlist:

    * report **regeneration** flips ``is_current`` across the owner's reports;
    * ``POST /reports/generate`` mints report rows against the owner's case.

    Asserted against the ROWS as well as the responses: a status code alone
    cannot tell "refused" from "reached the route and did nothing". Only the
    rows can.
    """
    world = shared_world
    case_id = world.shared_case.case_id
    report_id = world.shared_case.report_id

    async def _report():
        async with world.superuser_engine.begin() as conn:
            return (
                await conn.execute(
                    text(
                        "SELECT is_current, version, title FROM reports "
                        "WHERE report_id = :r"
                    ),
                    {"r": report_id},
                )
            ).first()

    before_report = await _report()

    attacks = (
        (
            "POST /cases/{id}/reports",
            "POST",
            f"/api/v1/cases/{case_id}/reports",
            {"report_types": ["closure_summary"]},
        ),
        (
            "POST /reports/generate",
            "POST",
            f"/api/v1/reports/generate?case_id={case_id}",
            {"report_types": ["closure_summary"]},
        ),
    )

    for label, method, path, body in attacks:
        response = await as_teammate(world, method, path, json=body)
        assert response.status_code in REFUSED, (
            f"{label}: a teammate with READ access reached a surface derived "
            f"from the owner's case ({response.status_code}): "
            f"{response.text[:300]}"
        )
        assert_no_private_content(response, label)

    after_report = await _report()
    assert after_report == before_report, (
        "a refused regeneration moved the owner's report set — is_current, the "
        f"version, or the title: {before_report} -> {after_report}"
    )

    # Regeneration's control is a DIFFERENT refusal, which is the point: the
    # owner reaches the state check (the case is not terminal) where the
    # teammate never resolves the case at all. Two refusals, and only one of
    # them tells the caller anything about the case.
    owner_regenerate = await as_owner(
        world,
        "POST",
        f"/api/v1/cases/{case_id}/reports",
        json={"report_types": ["closure_summary"]},
    )
    assert owner_regenerate.status_code == 400, (
        "control: the owner's own regeneration no longer reaches the state "
        f"check, so the teammate's 404 distinguishes nothing: "
        f"{owner_regenerate.text[:300]}"
    )


# -----------------------------------------------------------------------------
# The writes a share used to be thought to grant (#1898)
# -----------------------------------------------------------------------------
#
# A share is read visibility; every investigation write is the DRIVER's
# (ADR-020 D2), and a teammate drives only once the case is handed to them.
# The four surfaces below were the ones a teammate still reached: the turn (the
# route admits them and the SERVICE refuses), and three routes that resolved the
# case through the READ allowlist — resume, ``/title`` and ``PUT``. Each test
# drives the teammate first and asserts the rows, then drives the OWNER through
# the same call as the positive control, so "refused" cannot be satisfied by a
# route that refuses everybody.


class _RecordingTitleModel:
    """The title model, as a double that RECORDS every call.

    Never a live provider (the owner's no-live-LLM rule), and never a tripwire
    either: the owner's control has to be able to name the case, so this answers
    with a fixed title, and the assertion is on ``calls``. A teammate's
    ``/title`` must be refused before ANY call — the defect was a teammate
    spending a model call and then meeting ``update_case``'s owner check as a
    500.
    """

    TITLE = "Connection Pool Saturation Under Load"

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def route(self, **kwargs: Any):
        from faultmaven.infrastructure.llm.providers.base import (
            LLMResponse,
            StopReason,
        )

        self.calls.append(kwargs)
        return LLMResponse(
            content=self.TITLE,
            confidence=1.0,
            provider="probe-double",
            model="probe-double",
            tokens_used=0,
            response_time_ms=0,
            stop_reason=StopReason.STOP,
        )


class _DictSessionStore:
    """The case service's session store, as a dict.

    The probe app's ``CaseService`` is built with NO session store, which makes
    every resume — the owner's included — fail its link with 500. A resume
    battery whose control cannot pass measures nothing, so this test installs a
    store whose contents it can read back: the ``session:{id}:current_case_id``
    pointer IS the link.
    """

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def set(self, key: str, value: Any, ttl: Any = None) -> None:
        self.data[key] = value


@asynccontextmanager
async def _app_state(app, **overrides):
    """Swap ``app.state`` attributes for one test, and put them back.

    The app is MODULE-scoped, so a swap that outlived its test would rewire
    every later test in the file. Absent attributes are deleted again rather
    than left set to ``None``: a route reading ``getattr(state, name, None)``
    cannot tell the two apart, but a later fixture assigning to it could.
    """
    missing = object()
    saved = {name: getattr(app.state, name, missing) for name in overrides}
    for name, value in overrides.items():
        setattr(app.state, name, value)
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is missing:
                delattr(app.state, name)
            else:
                setattr(app.state, name, value)


async def _case_row(world, case_id):
    async with world.superuser_engine.connect() as conn:
        return (
            await conn.execute(
                text(
                    "SELECT title, state, current_turn, last_activity_at, version "
                    "FROM cases WHERE case_id = :c"
                ),
                {"c": case_id},
            )
        ).first()


async def test_a_teammates_turn_is_refused_by_the_service_and_costs_nothing(
    shared_world,
):
    """The turn: admitted by the route, refused 403 by the SERVICE (#1898).

    The route resolves the case through the READ allowlist ON PURPOSE: the
    owner check lives in ``InvestigationService._verify_access_and_reserve``,
    AFTER the ``Idempotency-Key`` replay (#1888), because receipts are keyed on
    the caller and a gate ahead of the replay would refuse the retry of a turn
    the caller did commit. So this is the one write whose refusal is a 403, and
    the one whose gate is in the service rather than at the route.

    The rest of this module wires a tripwire as the investigation service, which
    refuses NOTHING by itself — so here the real service is installed, over the
    real case repository and the turn cap as the composition root builds it
    (the SQL ledger). Its engine is a namespace whose model is a tripwire: the
    teammate must never get far enough to touch it, and the owner's control
    stops there.

    Asserted against the rows: no message, no turn advance, and — the part a
    gate in the wrong place gets wrong — no unit on ANYONE's daily allowance.
    The control is the owner's identical turn, which IS charged one unit to the
    owner's billing subject (organization X): that is what makes the teammate's
    zero a measurement rather than a ledger nothing writes to.
    """
    from faultmaven.container.providers.services import _build_turn_cap_service
    from faultmaven.modules.agent.domain.services.investigation_service.service import (  # noqa: E501
        InvestigationService,
    )
    from faultmaven.modules.case.infrastructure.sessionless_case_repository import (
        SessionlessCaseRepository,
    )

    world = shared_world
    case_id = world.shared_case.case_id
    path = f"/api/v1/cases/{case_id}/turns"

    service = InvestigationService(
        milestone_engine=SimpleNamespace(
            deps=SimpleNamespace(
                llm_provider=_Tripwire("llm_provider"),
                sanitizer=None,
                redis_client=None,
            )
        ),
        case_repository=SessionlessCaseRepository(),
        preprocessing_service=_Tripwire("preprocessing_service"),
        file_storage_service=_Tripwire("file_storage_service"),
        turn_cap=_build_turn_cap_service(),
    )

    async def _usage():
        async with world.superuser_engine.connect() as conn:
            return {
                (row[0], row[1]): row[2]
                for row in (
                    await conn.execute(
                        text(
                            "SELECT billing_subject_kind, billing_subject_id, "
                            "turn_count FROM turn_usage WHERE enterprise_id = :e"
                        ),
                        {"e": world.enterprise_id},
                    )
                ).all()
            }

    async def _messages():
        async with world.superuser_engine.connect() as conn:
            return (
                await conn.execute(
                    text("SELECT count(*) FROM case_messages WHERE case_id = :c"),
                    {"c": case_id},
                )
            ).scalar()

    before_case = await _case_row(world, case_id)
    before_messages = await _messages()
    assert await _usage() == {}, "the world started with a charged allowance"

    async with _app_state(world.app, investigation_service=service):
        refused = await as_teammate(
            world,
            "POST",
            path,
            data={"query": "PWNED"},
            headers={"Idempotency-Key": f"probe-teammate-{_RUN}-0001"},
        )

        assert refused.status_code == 403, (
            "a teammate's turn into a case they can READ was not refused by the "
            f"service's owner check ({refused.status_code}): {refused.text[:300]}"
        )
        assert_no_private_content(refused, f"POST {path}")
        assert await _usage() == {}, (
            "a refused teammate turn charged a daily-allowance unit — the cap "
            "ran before the owner check"
        )
        assert await _messages() == before_messages, "a refused turn wrote a row"
        assert (
            await _case_row(world, case_id) == before_case
        ), "a refused teammate turn moved the owner's case"

        # The control: the owner's identical turn passes the owner check and is
        # charged. What it does after that is the unwired engine's business
        # (the tripwire answers it), and is deliberately not pinned.
        owner = await as_owner(world, "POST", path, data={"query": "probe"})
        assert owner.status_code not in (403, 404), (
            "control: the owner's own turn was refused as a non-owner, so the "
            f"teammate's 403 is not attributable to ownership: {owner.text[:300]}"
        )
    assert await _usage() == {("organization", world.org_x): 1}, (
        "control: the owner's turn was not charged to the owner's billing "
        "subject, so the teammate's empty ledger proves nothing"
    )


async def test_a_teammate_cannot_resume_the_owners_case_in_a_session(shared_world):
    """``POST /cases/sessions/{sid}/resume/{case_id}`` is DRIVER only (ADR-020 D2).

    It writes ``cases.last_activity_at`` and points the session's
    ``current_case_id`` at the case, and it used to admit a teammate "matching
    ``submit_turn``" — on the premise that a teammate may post turns into a
    shared case, which the turn service has never allowed.

    The teammate names a session of THEIR OWN, so the session half of the route
    passes and only the case half can refuse. Two gates guard the case — the
    route's early check and the one inside ``link_session_to_case``. Both
    answer 403 ``CASE_NOT_DRIVER`` (#2806); the store staying empty shows it is
    the route's own refusal, issued before any session lookup, that answered.
    The service's half is pinned by ``TestTheLinkGatesTheCase``.
    """
    world = shared_world
    case_id = world.shared_case.case_id
    store = _DictSessionStore()

    minted_b = await as_teammate(world, "POST", "/api/v1/sessions", json={})
    minted_a = await as_owner(world, "POST", "/api/v1/sessions", json={})
    assert minted_b.status_code == 201, minted_b.text
    assert minted_a.status_code == 201, minted_a.text
    b_session = minted_b.json()["session_id"]
    a_session = minted_a.json()["session_id"]

    case_service = world.app.state.case_service
    saved_store = case_service.session_store
    case_service.session_store = store
    try:
        before = await _case_row(world, case_id)
        refused = await as_teammate(
            world, "POST", f"/api/v1/cases/sessions/{b_session}/resume/{case_id}"
        )
        assert refused.status_code == 403, (
            "a teammate resumed the owner's case in their session "
            f"({refused.status_code}): {refused.text[:300]}"
        )
        assert refused.headers.get("x-error-code") == "CASE_NOT_DRIVER"
        assert_no_private_content(refused, "POST .../resume/{case_id}")
        assert store.data == {}, "a refused resume moved a session pointer"
        assert (
            await _case_row(world, case_id) == before
        ), "a refused resume wrote the owner's case (last_activity_at)"

        owner = await as_owner(
            world, "POST", f"/api/v1/cases/sessions/{a_session}/resume/{case_id}"
        )
        assert owner.status_code == 200, (
            "control: the owner cannot resume their own case, so the teammate's "
            f"403 is not attributable to driving: {owner.text[:300]}"
        )
        assert store.data == {f"session:{a_session}:current_case_id": case_id}
    finally:
        case_service.session_store = saved_store
        await as_teammate(world, "DELETE", f"/api/v1/sessions/{b_session}")
        await as_owner(world, "DELETE", f"/api/v1/sessions/{a_session}")


async def test_a_teammate_cannot_name_the_owners_case_or_spend_a_model_call(
    shared_world,
):
    """``POST /cases/{id}/title`` refuses a teammate BEFORE any model call (#1898).

    Through the READ allowlist a teammate was admitted, the title was generated
    — on this case's evidence that is the model path, since the transcript holds
    no user line to extract from — and only then did ``update_case``'s owner
    check refuse the write, as a 500. One model call spent per attempt, by
    somebody who could never have saved the result.
    """
    from faultmaven.modules.case.api.title_generation import (
        EXTRACTIVE_MAX_CONTENT_LENGTH,
    )
    from faultmaven.modules.case.infrastructure.sessionless_case_repository import (
        SessionlessCaseRepository,
    )

    world = shared_world
    case_id = world.shared_case.case_id
    path = f"/api/v1/cases/{case_id}/title"
    model = _RecordingTitleModel()

    # Enough of the OWNER's chat to put the case on the model path. Below
    # ``EXTRACTIVE_MAX_CONTENT_LENGTH`` the title is extracted without a model
    # call, and a "no call was made" assertion would hold whoever asked. The
    # newest row is the "current query" the context builder leaves out, so the
    # long line goes first.
    long_line = (
        "the payments api starts timing out a few minutes after every deploy, "
        "the connection pool on the primary saturates, retries pile up behind "
        "it, and a restart of the api pods clears it for roughly ten minutes "
        "before the timeouts come back and the checkout error rate climbs "
        "again, which is what we need to explain before the next release "
        "window opens on thursday"
    )
    assert len(long_line) >= EXTRACTIVE_MAX_CONTENT_LENGTH
    repository = SessionlessCaseRepository()
    async with _as_enterprise(world.enterprise_id):
        for turn, content in ((2, long_line), (3, "any ideas on where to look")):
            await repository.add_message(
                case_id, {"role": "user", "content": content, "turn_number": turn}
            )

    async with _app_state(world.app, llm_provider=model):
        refused = await as_teammate(world, "POST", path, json={})
        assert refused.status_code == 403, (
            "a teammate's /title on a case they can READ was not refused as "
            f"not its driver ({refused.status_code}): {refused.text[:300]}"
        )
        assert refused.headers.get("x-error-code") == "CASE_NOT_DRIVER"
        assert_no_private_content(refused, f"POST {path}")
        assert model.calls == [], (
            f"a refused teammate spent {len(model.calls)} model call(s) naming "
            "the owner's case"
        )
        assert (await _case_row(world, case_id))[0] == SHARED_TITLE

        owner = await as_owner(world, "POST", path, json={})
        assert owner.status_code == 200, (
            "control: the owner cannot name their own case, so the teammate's "
            f"403 is not attributable to driving: {owner.text[:300]}"
        )
    assert len(model.calls) == 1, (
        "control: the owner's call did not reach the model, so the teammate's "
        f"zero calls prove nothing: {model.calls}"
    )
    assert (await _case_row(world, case_id))[0] == _RecordingTitleModel.TITLE


async def test_a_teammate_put_is_refused_as_not_the_driver_even_when_terminal(
    shared_world,
):
    """``PUT /cases/{id}`` resolves the case through OWNERSHIP at the route (#1898).

    The service's own ``update_case`` was already owner-only, so on an ACTIVE
    case a teammate's PUT was refused either way (``test_a_share_grants_read_
    not_write`` pins that). What the route's read-arm lookup still did was
    answer a teammate's PUT on a TERMINAL case with **409 CASE_TERMINAL** — a
    write refused for the case's state rather than for who asked, telling a
    non-owner the case's lifecycle. Driver-only at the route, the teammate gets
    403 ``CASE_NOT_DRIVER`` (#2806; it was the absent case's 404), and the
    OWNER still gets the 409.
    """
    world = shared_world
    case_id = world.shared_case.case_id
    path = f"/api/v1/cases/{case_id}"

    # Control on the active case: the owner's PUT lands.
    owner_edit = await as_owner(
        world, "PUT", path, json={"title": f"{SHARED}-owner-rename"}
    )
    assert (
        owner_edit.status_code == 200
    ), f"control: the owner cannot update their own case: {owner_edit.text[:300]}"

    closed = await as_owner(world, "POST", f"{path}/close", json={})
    assert (
        closed.status_code == 200
    ), f"control: the owner cannot close their own case: {closed.text[:300]}"
    before = await _case_row(world, case_id)
    assert before[1] == "closed"

    refused = await as_teammate(world, "PUT", path, json={"title": "PWNED"})
    assert refused.status_code == 403, (
        "a teammate's PUT on the owner's terminal case was answered as a state "
        f"conflict rather than as not its driver ({refused.status_code}): "
        f"{refused.text[:300]}"
    )
    assert refused.headers.get("x-error-code") == "CASE_NOT_DRIVER"
    assert_no_private_content(refused, f"PUT {path}")
    assert await _case_row(world, case_id) == before

    owner_terminal = await as_owner(world, "PUT", path, json={"title": "late"})
    assert owner_terminal.status_code == 409, (
        "control: the owner's PUT on their own closed case no longer reaches the "
        f"terminal gate, so the teammate's 403 distinguishes nothing: "
        f"{owner_terminal.text[:300]}"
    )
    assert owner_terminal.headers.get("x-error-code") == "CASE_TERMINAL"


# =============================================================================
# The case driver (ADR-020, #1898): who may move it, and to whom
# =============================================================================


async def _driver_state(world, case_id: str):
    """``(driver_id, version)`` and the case's ``case_driver_changed`` rows,
    read as the superuser so RLS cannot hide a write the API denied."""
    async with world.superuser_engine.begin() as conn:
        row = (
            await conn.execute(
                text("SELECT driver_id, version FROM cases WHERE case_id = :c"),
                {"c": case_id},
            )
        ).first()
        audits = (
            await conn.execute(
                text(
                    "SELECT user_id, details FROM user_audit_log "
                    "WHERE event_type = 'case_driver_changed' AND resource_id = :c "
                    "ORDER BY audit_id"
                ),
                {"c": case_id},
            )
        ).all()
    return tuple(row), [tuple(a) for a in audits]


async def test_the_driver_routes_refuse_the_other_party(world):
    """Across the wall (both arms): A can neither read B's candidates nor take
    B's case, and B cannot hand its case to A — A is in no team the case is
    shared with, so A is not a candidate. In the same-enterprise arm RLS admits
    both accounts, so that 422 is the server's candidate check alone."""
    case_id = world.b.case.case_id
    candidates_path = f"/api/v1/cases/{case_id}/driver-candidates"
    driver_path = f"/api/v1/cases/{case_id}/driver"
    before = await _driver_state(world, case_id)

    candidates = await as_a(world, "GET", candidates_path)
    take = await as_a(world, "PUT", driver_path, json={"driver_id": world.a.user_id})
    for label, response in (
        (f"GET {candidates_path}", candidates),
        (f"PUT {driver_path}", take),
    ):
        assert response.status_code == 404, (
            f"{label}: the other party must get the absent-case answer, got "
            f"{response.status_code}: {response.text[:300]}"
        )
        assert_no_b_content(response, label)

    handed = await as_b(world, "PUT", driver_path, json={"driver_id": world.a.user_id})
    assert handed.status_code == 422, (
        "B handed its case to an account in no team the case is shared with "
        f"({handed.status_code}): {handed.text[:300]}"
    )

    assert (
        await _driver_state(world, case_id) == before
    ), "a refused driver change moved the row or wrote an audit row"

    # The control: B reads its own candidates, and A is not one of them.
    own = await as_b(world, "GET", candidates_path)
    assert own.status_code == 200, f"control: {own.text[:300]}"
    ids = [c["user_id"] for c in own.json()["candidates"]]
    assert ids[0] == world.b.user_id
    assert world.a.user_id not in ids


async def test_a_teammate_can_neither_take_the_wheel_nor_list_the_candidates(
    shared_world,
):
    """No open takeover (ADR-020 D4): B reads A's case through T, and that is
    all — 403, not 404, because B demonstrably sees the case."""
    world = shared_world
    case_id = world.shared_case.case_id
    before = await _driver_state(world, case_id)

    candidates = await as_teammate(
        world, "GET", f"/api/v1/cases/{case_id}/driver-candidates"
    )
    take = await as_teammate(
        world,
        "PUT",
        f"/api/v1/cases/{case_id}/driver",
        json={"driver_id": world.user_b},
    )

    assert (candidates.status_code, take.status_code) == (403, 403), (
        candidates.text[:200],
        take.text[:200],
    )
    assert_no_private_content(candidates, "GET .../driver-candidates")
    assert_no_private_content(take, "PUT .../driver")
    assert await _driver_state(world, case_id) == before


_RUNBOOKS_OFF = {"use_runbooks": False, "use_builtin_runbooks": False}


async def _runbook_switches(world, case_id: str):
    """Both switches as stored, read as the superuser."""
    async with world.superuser_engine.begin() as conn:
        row = await conn.execute(
            text(
                "SELECT use_runbooks, use_builtin_runbooks FROM cases "
                "WHERE case_id = :c"
            ),
            {"c": case_id},
        )
        return tuple(row.one())


async def test_the_runbook_switches_refuse_the_other_party(world):
    """Across the wall (both arms) B's case is absent to A, and keeps its
    switches. The control is B's own write, under row security."""
    case_id = world.b.case.case_id
    path = f"/api/v1/cases/{case_id}/runbook-use"

    refused = await as_a(world, "PUT", path, json=_RUNBOOKS_OFF)
    assert refused.status_code == 404, refused.text[:300]
    assert_no_b_content(refused, f"PUT {path}")
    assert await _runbook_switches(world, case_id) == (True, True)

    own = await as_b(world, "PUT", path, json=_RUNBOOKS_OFF)
    assert own.status_code == 200, f"control: {own.text[:300]}"
    assert await _runbook_switches(world, case_id) == (False, False)


async def test_a_teammate_cannot_set_the_runbook_switches(shared_world):
    """B reads A's case through T and does not drive it: 403, nothing written."""
    world = shared_world
    case_id = world.shared_case.case_id
    path = f"/api/v1/cases/{case_id}/runbook-use"

    refused = await as_teammate(world, "PUT", path, json=_RUNBOOKS_OFF)
    assert refused.status_code == 403, refused.text[:300]
    assert refused.headers.get("x-error-code") == "CASE_NOT_DRIVER"
    assert_no_private_content(refused, f"PUT {path}")
    assert await _runbook_switches(world, case_id) == (True, True)


async def test_a_hand_off_moves_the_investigation_writes_and_not_governance(
    shared_world,
):
    """The whole of ADR-020 D2-D4 on one shared case, end to end, as rows.

    A hands the case to B: B now holds the investigation writes and A does
    not; A keeps governance and B does not get it; each side's ``access=write``
    list follows; B hands it back and the stored driver returns to NULL.
    """
    world = shared_world
    case_id = world.shared_case.case_id

    listed = await as_owner(world, "GET", f"/api/v1/cases/{case_id}/driver-candidates")
    assert listed.status_code == 200, listed.text[:300]
    candidates = listed.json()["candidates"]
    assert [c["user_id"] for c in candidates] == [world.user_a, world.user_b]
    assert "@" not in listed.text, "a candidate list leaked an email address"

    handed = await as_owner(
        world,
        "PUT",
        f"/api/v1/cases/{case_id}/driver",
        json={"driver_id": world.user_b},
    )
    assert handed.status_code == 200, handed.text[:300]
    assert handed.json()["driver_id"] == world.user_b
    (driver, version), audits = await _driver_state(world, case_id)
    assert driver == world.user_b
    assert [a[0] for a in audits] == [world.user_a]

    # Investigation writes: the driver's, not the creator's.
    by_driver = await as_teammate(
        world, "PUT", f"/api/v1/cases/{case_id}", json={"title": "Driven by B"}
    )
    by_creator = await as_owner(
        world, "PUT", f"/api/v1/cases/{case_id}", json={"title": "Creator write"}
    )
    assert by_driver.status_code == 200, by_driver.text[:300]
    assert by_creator.status_code == 403, by_creator.text[:300]
    assert by_creator.headers.get("x-error-code") == "CASE_NOT_DRIVER"

    # Governance: the creator's, not the driver's.
    driver_delete = await as_teammate(world, "DELETE", f"/api/v1/cases/{case_id}")
    driver_unshare = await as_teammate(
        world,
        "DELETE",
        f"/api/v1/cases/{case_id}/team-shares/{world.team_shared}",
    )
    assert driver_delete.status_code == 403, driver_delete.text[:300]
    assert driver_unshare.status_code == 403, driver_unshare.text[:300]

    # access=write follows the wheel on both sides.
    b_writes = await as_teammate(world, "GET", "/api/v1/cases?access=write")
    a_writes = await as_owner(world, "GET", "/api/v1/cases?access=write")
    assert case_id in _ids(b_writes.json(), "case_id")
    assert case_id not in _ids(a_writes.json(), "case_id")
    assert world.private_case.case_id in _ids(a_writes.json(), "case_id")

    back = await as_teammate(
        world,
        "PUT",
        f"/api/v1/cases/{case_id}/driver",
        json={"driver_id": world.user_a},
    )
    assert back.status_code == 200, back.text[:300]
    (driver, later_version), audits = await _driver_state(world, case_id)
    assert driver is None, "naming the creator must store NULL"
    assert later_version > version
    assert [a[0] for a in audits] == [world.user_a, world.user_b]

    async with world.superuser_engine.begin() as conn:
        title = (
            await conn.execute(
                text("SELECT title FROM cases WHERE case_id = :c"), {"c": case_id}
            )
        ).scalar()
    assert title == "Driven by B"


async def test_unsharing_the_drivers_last_read_path_hands_the_case_back(
    shared_world,
):
    """Release on unshare (ADR-020 D3), as rows: the creator withdraws T while
    B drives through it; B's driving goes back to the creator, with its audit
    row, and B can no longer write the case."""
    world = shared_world
    case_id = world.shared_case.case_id
    handed = await as_owner(
        world,
        "PUT",
        f"/api/v1/cases/{case_id}/driver",
        json={"driver_id": world.user_b},
    )
    assert handed.status_code == 200, handed.text[:300]

    unshared = await as_owner(
        world,
        "DELETE",
        f"/api/v1/cases/{case_id}/team-shares/{world.team_shared}",
    )
    assert unshared.status_code in (200, 204), unshared.text[:300]

    (driver, _), audits = await _driver_state(world, case_id)
    assert driver is None
    assert '"reason": "unshared"' in audits[-1][1]
    write = await as_teammate(
        world, "PUT", f"/api/v1/cases/{case_id}", json={"title": "After unshare"}
    )
    assert write.status_code == 404, write.text[:300]


async def test_a_driver_who_leaves_the_team_hands_the_case_back(shared_world):
    """Release on leaving a team (ADR-020 D3), through the real leave route:
    B drives A's case through T and leaves T, so the case goes back to A —
    before the membership write, with B's own audit row."""
    world = shared_world
    case_id = world.shared_case.case_id
    handed = await as_owner(
        world,
        "PUT",
        f"/api/v1/cases/{case_id}/driver",
        json={"driver_id": world.user_b},
    )
    assert handed.status_code == 200, handed.text[:300]

    left = await as_teammate(
        world, "DELETE", f"/api/v1/teams/{world.team_shared}/members/me"
    )
    assert left.status_code in (200, 204), left.text[:300]

    (driver, _), audits = await _driver_state(world, case_id)
    assert driver is None
    assert audits[-1][0] == world.user_b
    assert '"reason": "left_team"' in audits[-1][1]
    owner_write = await as_owner(
        world, "PUT", f"/api/v1/cases/{case_id}", json={"title": "Mine again"}
    )
    assert owner_write.status_code == 200, owner_write.text[:300]


# =============================================================================
# The inventory — derived from the live app, not from memory
# =============================================================================
#
# CARRIED OVER FROM ``test_two_tenant_surface_probe`` ENTRY FOR ENTRY. Every line
# below is a coverage decision someone made about a live route, and Phase 1
# deletes the module those decisions were written in; moving them here is what
# stops the deletion from silently dropping them. The two tests at the end are
# the only assertions in this file that pass on main today, and they are
# deliberately UNMARKED: they read the OpenAPI document and this dictionary, and
# nothing about the enterprise key.
#
# A hand-written list of "the surfaces that carry tenant data" is wrong the day
# after it is written. So the set is COMPUTED from the running application's
# OpenAPI document, and this file only has to say, for each computed operation,
# whether it is probed or deliberately not. A new route carrying a ``{case_id}``
# fails the suite until someone decides which.
#
# The classifier is deliberately crude and over-inclusive: any operation whose
# path, request body or query string names an identifier that can address
# another tenant's row. Over-inclusion costs an inventory line; under-inclusion
# costs a surface nobody probed.

#: Path parameters that name a tenant-owned row. ``component_name`` and ``role``
#: are the two path parameters that do not (a health component, an RBAC role
#: name), and their absence here is the whole of the exclusion.
TENANT_SCOPED_PATH_PARAMS = frozenset(
    {
        "case_id",
        "conversion_id",
        "document_id",
        "draft_id",
        "evidence_id",
        "file_id",
        "grant_id",
        "invitation_id",
        "report_id",
        "session_id",
        "team_id",
        "user_id",
        "username",
    }
)

#: Request-body and query fields that can name someone else's row. ``client_id``
#: is excluded: it identifies an OAuth client, not a tenant resource.
#:
#: ``organization_id`` stays in the set even though ADR-017 demotes it to billing
#: attribution: it is the field name the live app publishes today, and dropping
#: it would silently narrow the derived surface set. ``enterprise_id`` is listed
#: beside it so the derivation keeps working the moment Phase 7 swaps the
#: published field — the classifier is meant to be over-inclusive, and an extra
#: name costs an inventory line where a missing one costs an unprobed surface.
TENANT_SCOPED_FIELDS = frozenset(
    {
        "case_id",
        "enterprise_id",
        "organization_id",
        "session_id",
        "team_id",
        "user_id",
        "draft_ids",
        "document_ids",
        "item_ids",
    }
)

_PROBED = "probed"
_FINDING = "finding"
_EXEMPT = "exempt"

#: Every tenant-scoped operation, and what this module does about it.
#:
#: ``_PROBED`` — an attack and a positive control exist above.
#: ``_FINDING`` — the boundary does NOT hold; asserted as it behaves, with an
#:   issue reference, so a fix turns the case red.
#: ``_EXEMPT`` — deliberately not probed, with the reason. Every reason is a
#:   claim about the route, so it can be checked; "no time" is not one of them.
SURFACE_INVENTORY: dict[tuple[str, str], tuple[str, str]] = {
    # --- cases: read ------------------------------------------------------
    ("GET", "/api/v1/cases"): (_PROBED, "case list + the team_id filter"),
    ("POST", "/api/v1/cases"): (
        _PROBED,
        "creation stamps the caller's enterprise and billing organization",
    ),
    ("POST", "/api/v1/cases/search"): (
        _PROBED,
        "search, plus injected foreign identifiers",
    ),
    ("GET", "/api/v1/cases/{case_id}"): (_PROBED, "case detail"),
    ("GET", "/api/v1/cases/{case_id}/ui"): (_PROBED, "case UI projection"),
    ("GET", "/api/v1/cases/{case_id}/messages"): (_PROBED, "transcript"),
    ("GET", "/api/v1/cases/{case_id}/record"): (
        _PROBED,
        "an archived case with its archive, written and read as the runtime role",
    ),
    ("GET", "/api/v1/cases/{case_id}/analytics"): (_PROBED, "counts are inference"),
    ("GET", "/api/v1/cases/{case_id}/report-recommendations"): (
        _PROBED,
        "refusal shape (404 vs the owner's 400)",
    ),
    # --- cases: write -----------------------------------------------------
    ("PUT", "/api/v1/cases/{case_id}"): (_PROBED, "mutation battery, row-checked"),
    ("DELETE", "/api/v1/cases/{case_id}"): (_PROBED, "mutation battery, row-checked"),
    ("POST", "/api/v1/cases/{case_id}/close"): (
        _PROBED,
        "mutation battery, row-checked",
    ),
    ("POST", "/api/v1/cases/{case_id}/title"): (_PROBED, "case-addressed battery"),
    ("POST", "/api/v1/cases/{case_id}/turns"): (_PROBED, "case-addressed battery"),
    ("POST", "/api/v1/cases/{case_id}/reports"): (_PROBED, "case-addressed battery"),
    ("POST", "/api/v1/cases/{case_id}/team-shares"): (
        _PROBED,
        "both directions, resource_shares checked",
    ),
    ("DELETE", "/api/v1/cases/{case_id}/team-shares/{team_id}"): (
        _PROBED,
        "unshare, resource_shares checked",
    ),
    ("GET", "/api/v1/cases/{case_id}/driver-candidates"): (
        _PROBED,
        "both walls (404) and the teammate (403); names only, no email",
    ),
    ("PUT", "/api/v1/cases/{case_id}/driver"): (
        _PROBED,
        "both walls, the teammate's takeover (403), a non-candidate (422); rows",
    ),
    ("PUT", "/api/v1/cases/{case_id}/runbook-use"): (
        _PROBED,
        "both walls (404) and the teammate (403); the stored switches",
    ),
    # --- evidence, files --------------------------------------------------
    ("GET", "/api/v1/cases/{case_id}/evidence"): (_PROBED, "evidence listing"),
    ("GET", "/api/v1/cases/{case_id}/evidence/{evidence_id}"): (
        _PROBED,
        "evidence detail",
    ),
    ("GET", "/api/v1/cases/{case_id}/uploaded-files"): (_PROBED, "file listing"),
    ("GET", "/api/v1/cases/{case_id}/uploaded-files/{file_id}"): (
        _PROBED,
        "file detail",
    ),
    ("PATCH", "/api/v1/cases/{case_id}/evidence/{evidence_id}/classification"): (
        _EXEMPT,
        "the route is feature-disabled — it answers 404 "
        "'Reclassification endpoint is not enabled' to its OWNER, so an "
        "attacker-side 404 would be indistinguishable from the tenant check. "
        "Re-probe when the flag is turned on.",
    ),
    # --- auth session resume onto a case --------------------------------
    ("POST", "/api/v1/cases/sessions/{session_id}/resume/{case_id}"): (
        _PROBED,
        "case-addressed battery",
    ),
    # --- reports -----------------------------------------------------------
    ("GET", "/api/v1/cases/{case_id}/reports"): (_PROBED, "case-nested listing"),
    ("GET", "/api/v1/cases/{case_id}/reports/{report_id}/download"): (
        _PROBED,
        "report download",
    ),
    ("GET", "/api/v1/reports/case/{case_id}"): (_PROBED, "reports by case"),
    ("GET", "/api/v1/reports/{report_id}"): (_PROBED, "report by id"),
    ("PUT", "/api/v1/reports/{report_id}"): (_PROBED, "report edit, row-checked"),
    ("DELETE", "/api/v1/reports/{report_id}"): (
        _PROBED,
        "report delete, row-checked",
    ),
    ("GET", "/api/v1/reports/{report_id}/versions"): (_PROBED, "version history"),
    ("POST", "/api/v1/reports/generate"): (_PROBED, "case_id rides in the query"),
    ("POST", "/api/v1/reports/{report_id}/link-case"): (
        _PROBED,
        "closure link, row-checked (linked_to_closure)",
    ),
    # --- knowledge ---------------------------------------------------------
    ("GET", "/api/v1/knowledge/documents/{document_id}"): (_PROBED, "item read"),
    ("GET", "/api/v1/knowledge/documents/{document_id}/snippet"): (
        _PROBED,
        "item snippet",
    ),
    ("PUT", "/api/v1/knowledge/documents/{document_id}"): (
        _PROBED,
        "item edit, row-checked",
    ),
    ("DELETE", "/api/v1/knowledge/documents/{document_id}"): (
        _PROBED,
        "item delete, row-checked",
    ),
    ("POST", "/api/v1/knowledge/runbooks/create"): (
        _PROBED,
        "publish into another tenant's team, rows checked",
    ),
    ("POST", "/api/v1/knowledge/documents"): (
        _PROBED,
        "upload a runbook file into another tenant's team, rows checked",
    ),
    ("POST", "/api/v1/knowledge/convert"): (
        _EXEMPT,
        "multipart upload whose conversion pass needs a live LLM provider. Its "
        "team_id travels the identical share-resolution path as "
        "POST /knowledge/runbooks/create, which IS probed for a planted share.",
    ),
    ("GET", "/api/v1/knowledge/conversions/{conversion_id}"): (
        _PROBED,
        "conversion detail",
    ),
    ("GET", "/api/v1/knowledge/conversions/by-case/{case_id}"): (
        _PROBED,
        "conversion by case",
    ),
    ("PUT", "/api/v1/knowledge/conversions/{conversion_id}/drafts/{draft_id}"): (
        _PROBED,
        "draft edit, row-checked",
    ),
    ("DELETE", "/api/v1/knowledge/conversions/{conversion_id}/drafts/{draft_id}"): (
        _PROBED,
        "draft discard, row-checked",
    ),
    (
        "POST",
        "/api/v1/knowledge/conversions/{conversion_id}/drafts/{draft_id}/verify",
    ): (
        _PROBED,
        "draft verify, row-checked",
    ),
    ("POST", "/api/v1/knowledge/drafts/verify-batch"): (
        _EXEMPT,
        "no positive control in-process: the batch path answers 'Conversion "
        "job not found' to the draft's OWNER, so an attacker-side failure "
        "would be indistinguishable from the endpoint being broken. The same "
        "rows are probed one at a time through the per-draft verify above.",
    ),
    # --- admin and break-glass --------------------------------------------
    ("GET", "/api/v1/admin/cases/{case_id}"): (
        _PROBED,
        "organization admin refused; operator needs a grant naming the case",
    ),
    ("GET", "/api/v1/admin/cases/{case_id}/messages"): (
        _PROBED,
        "organization admin refused; operator needs a grant naming the case",
    ),
    ("GET", "/api/v1/admin/grants"): (
        _PROBED,
        "the caller-supplied tenant list filter",
    ),
    ("POST", "/api/v1/admin/grants"): (
        _PROBED,
        "organization admin refused; operator mints",
    ),
    ("POST", "/api/v1/admin/grants/{grant_id}/revoke"): (
        _EXEMPT,
        "a grant row is operator-scoped, not tenant-scoped, and revoking one "
        "only REMOVES access — there is no cross-enterprise read to attack. The "
        "organization-admin arm is covered by the all-admin-routes battery.",
    ),
    ("GET", "/api/v1/admin/users"): (
        _PROBED,
        "the operator account list spans enterprises as metadata; its "
        "caller-supplied enterprise filter is probed with B's id — B's accounts "
        "listed not manageable and without roles, no B content",
    ),
    ("GET", "/api/v1/admin/users/{user_id}"): (
        _PROBED,
        "organization admin refused; operator confined to their own "
        "enterprise (#1318), with the absent-id answer as the comparison",
    ),
    ("POST", "/api/v1/admin/users/{user_id}/deactivate"): (
        _PROBED,
        "operator mutation battery, row-checked (#1318)",
    ),
    ("POST", "/api/v1/admin/users/{user_id}/activate"): (
        _PROBED,
        "operator mutation battery, row-checked (#1318)",
    ),
    ("POST", "/api/v1/admin/users/{user_id}/roles"): (
        _PROBED,
        "operator mutation battery, row-checked (#1318)",
    ),
    ("DELETE", "/api/v1/admin/users/{user_id}/roles/{role}"): (
        _PROBED,
        "operator mutation battery, row-checked (#1318)",
    ),
    ("POST", "/api/v1/auth/users/{user_id}/revoke-tokens"): (
        _PROBED,
        "operator mutation battery, row-checked (#1318)",
    ),
    ("DELETE", "/api/v1/auth/users/{username}"): (
        _PROBED,
        "operator mutation battery — exercisable now that it refuses; the row "
        "check afterwards is what says the account survived (#1318)",
    ),
    # --- auth sessions (Redis-backed, not a SQL tenant surface) ------------
    #
    # `GET /api/v1/sessions` and `POST /api/v1/sessions` are both DELIBERATELY
    # ABSENT, and for the same reason: neither takes a tenant-addressed
    # identifier in its path, body or query any more, so the classifier does
    # not derive them and an entry would fail the stale half of the inventory
    # test. The mint lost its `user_id` query parameter — which let a caller
    # name the identity it bound — in contract 6.0.0; the listing lost the
    # identical parameter in 7.0.0 (#1447 §1), where it had been a FILTER on a
    # route that took no auth dependency at all. Whose sessions the listing
    # answers with is now the caller's own id and nothing else.
    #
    # The exemption that used to sit here claimed the listing was unprobeable
    # because "with no store the listing answers the same empty page to every
    # caller, so no control exists". That was a property of `RedisSessionStore`,
    # whose `list_sessions()` was a stub until #2297, and not of the route: an
    # in-memory stand-in service, deleted by #1855, shipped a working one. Both
    # routes ARE probed —
    # `tests/integration/security/test_unauthenticated_session_surface.py`
    # drives them against the real service, anonymously and as a foreign
    # authenticated caller, which is the arm this module has never had.
    ("GET", "/api/v1/sessions/{session_id}"): (
        _PROBED,
        "auth-session battery: A reads B's session, B's own read is the control",
    ),
    ("PUT", "/api/v1/sessions/{session_id}"): (
        _PROBED,
        "auth-session battery, row-checked: A's refused update leaves B's "
        "session unchanged, and B's own update is the control",
    ),
    ("DELETE", "/api/v1/sessions/{session_id}"): (
        _PROBED,
        "auth-session battery, row-checked: a refused delete leaves B's "
        "session alive",
    ),
    ("POST", "/api/v1/sessions/{session_id}/archive"): (
        _PROBED,
        "auth-session battery, row-checked: A's refused archive leaves B's "
        "session active, and B's own archive is the control",
    ),
    ("POST", "/api/v1/sessions/{session_id}/heartbeat"): (
        _FINDING,
        "the boundary does NOT hold: this route takes no auth dependency at "
        "all, so A — or nobody at all — can extend B's session lifetime. "
        "Asserted as it behaves in the battery above; it is coupled to the "
        "mint, which cannot require auth in this repository alone, and both "
        "close together under #1460.",
    ),
    # --- teams and the consent that forms them (ADR-017 D4) -----------------
    #
    # ``POST /api/v1/teams`` and ``GET /api/v1/invitations`` are absent from
    # this table for the same reason ``GET /api/v1/teams`` is: neither takes a
    # tenant-addressed identifier in its path, body or query — both are scoped
    # entirely by the caller's own token — so the classifier does not derive
    # them and an entry here would fail the stale half of the inventory test.
    # Both ARE probed, by the two consent tests named below.
    ("GET", "/api/v1/teams/{team_id}/members"): (
        _PROBED,
        "roster; the wall test reads it as the other enterprise",
    ),
    ("DELETE", "/api/v1/teams/{team_id}/members/me"): (
        _PROBED,
        "leave; the wall test aims it at the other enterprise's team",
    ),
    ("POST", "/api/v1/teams/{team_id}/invitations"): (
        _PROBED,
        "the domain rule, both refusals, and the consent flow's own invite",
    ),
    ("GET", "/api/v1/teams/{team_id}/invitations"): (
        _PROBED,
        "the admin's list, read across the wall",
    ),
    ("DELETE", "/api/v1/teams/{team_id}/invitations/{invitation_id}"): (
        _PROBED,
        "revoke, aimed across the wall",
    ),
    ("POST", "/api/v1/invitations/{invitation_id}/accept"): (
        _PROBED,
        "the forged accept: a valid token, another enterprise's invitation id",
    ),
    ("DELETE", "/api/v1/invitations/{invitation_id}"): (
        _PROBED,
        "decline, aimed at another enterprise's invitation",
    ),
    # --- development-only ---------------------------------------------------
    ("GET", "/debug/cases/{case_id}/causal-graph"): (
        _PROBED,
        "200 to everyone; the BODY is the boundary",
    ),
}


def tenant_scoped_operations(app) -> dict[tuple[str, str], str]:
    """Every operation in the LIVE app that can address a tenant-owned row."""
    spec = app.openapi()
    schemas = spec.get("components", {}).get("schemas", {})

    def properties(schema: dict) -> set:
        ref = schema.get("$ref")
        if ref:
            return set(schemas.get(ref.split("/")[-1], {}).get("properties", {}) or {})
        return set(schema.get("properties", {}) or {})

    found: dict[tuple[str, str], str] = {}
    for path, operations in spec["paths"].items():
        path_params = set(re.findall(r"\{([^}]+)\}", path))
        for method, operation in operations.items():
            if method not in ("get", "post", "put", "patch", "delete"):
                continue
            reasons = []
            if path_params & TENANT_SCOPED_PATH_PARAMS:
                reasons.append(
                    "path:" + ",".join(sorted(path_params & TENANT_SCOPED_PATH_PARAMS))
                )
            for content in (
                (operation.get("requestBody") or {}).get("content", {}).values()
            ):
                hit = properties(content.get("schema", {})) & TENANT_SCOPED_FIELDS
                if hit:
                    reasons.append("body:" + ",".join(sorted(hit)))
            query = sorted(
                parameter["name"]
                for parameter in operation.get("parameters", [])
                if parameter.get("in") == "query"
                and parameter["name"] in TENANT_SCOPED_FIELDS
            )
            if query:
                reasons.append("query:" + ",".join(query))
            if reasons:
                found[(method.upper(), path)] = ";".join(sorted(set(reasons)))
    return found


def test_every_tenant_scoped_route_is_in_the_inventory(probe_app):
    """A new tenant-scoped route fails this module until someone classifies it.

    This is the only assertion here that cannot rot silently. Everything else
    describes surfaces that existed when it was written; this one asks the
    running application what surfaces exist now.

    It fails in both directions on purpose. An operation missing from the
    inventory is an unprobed surface. An inventory entry with no matching
    operation is a probe aimed at a route that no longer exists — which, left
    alone, is a green test asserting nothing about anything.
    """
    live = tenant_scoped_operations(probe_app.app)

    unclassified = {
        key: why for key, why in live.items() if key not in SURFACE_INVENTORY
    }
    assert not unclassified, (
        "these tenant-scoped operations are not in SURFACE_INVENTORY — probe "
        "them, or add an entry saying why not:\n"
        + "\n".join(
            f"  {m} {p}  ({why})" for (m, p), why in sorted(unclassified.items())
        )
    )

    stale = sorted(set(SURFACE_INVENTORY) - set(live))
    assert not stale, (
        "these SURFACE_INVENTORY entries name operations the app no longer "
        "exposes (or no longer classifies as tenant-scoped):\n"
        + "\n".join(f"  {m} {p}" for m, p in stale)
    )


def test_the_inventory_states_a_reason_for_every_unprobed_surface():
    """An exemption without a reason is an unprobed surface with a nice name."""
    for (method, path), (disposition, reason) in SURFACE_INVENTORY.items():
        assert disposition in (
            _PROBED,
            _FINDING,
            _EXEMPT,
        ), f"{method} {path}: unknown disposition {disposition!r}"
        assert reason.strip(), f"{method} {path}: no reason given"
        if disposition == _EXEMPT:
            # Read literally. A ``see <METHOD> <path>`` cross-reference used to
            # be resolved here, because the six Redis session rows shared one
            # reason; #1447 replaced those rows and no entry cross-references
            # any more, so the resolver was guarding a form nothing used and
            # describing rows that no longer exist. Dropping it also makes the
            # rule STRICTER: a re-introduced ``"see GET /api/v1/sessions"`` is
            # 24 characters and fails this outright, where resolving it would
            # have let a pointer stand in for a reason.
            assert len(reason) > 40, (
                f"{method} {path}: an exemption reason has to say what about "
                f"the route makes it unprobeable, not {reason!r}"
            )
        if disposition == _FINDING:
            assert (
                "#" in reason
            ), f"{method} {path}: a finding must name the issue that tracks it"


# =============================================================================
# The guards that run today — and the last word on residue
# =============================================================================


def test_the_search_injection_names_only_real_request_fields():
    """A body field the request model does not declare is an injection of nothing.

    ``CaseSearchRequest`` takes pydantic's default ``extra="ignore"``, so a key
    it has never heard of is dropped before any handler sees it: the request
    succeeds, the assertion that follows passes, and the probe has measured the
    parser. This runs today, unmarked, because it needs neither the enterprise
    schema nor the binder — only the live model — and it is the thing that would
    have caught an ``enterprise_id`` in that body.

    Bidirectional, for the same reason the route inventory is. Forward: every key
    the injection sends must be a declared field. Backward: every declared field
    that can name another principal's row must be one the injection sends, so a
    new selector cannot appear on the model without someone deciding whether it
    is attackable.
    """
    from faultmaven.models.api_models import CaseSearchRequest

    declared = set(CaseSearchRequest.model_fields)

    undeclared = sorted(set(INJECTED_SEARCH_KEYS) - declared)
    assert not undeclared, (
        "the search-injection body names fields CaseSearchRequest does not "
        f"declare, so pydantic drops them and the injection asserts nothing: "
        f"{undeclared}"
    )

    uninjected = sorted((declared & TENANT_SCOPED_FIELDS) - set(INJECTED_SEARCH_KEYS))
    assert not uninjected, (
        "CaseSearchRequest declares tenant-shaped fields the injection cases do "
        f"not send, so nothing shows whether they select: {uninjected}"
    )


# =============================================================================
# Teams form by consent (ADR-017 D4)
# =============================================================================
#
# The consent flow is the one place on this API where a *new* audience is
# created, so it is the one place a mistake widens the wall rather than merely
# leaking through it. Two claims are tested here and they are different:
#
# * inside one enterprise, consent WORKS and is what carries the share — the
#   positive control, without which every refusal below is satisfiable by a
#   feature that never functions;
# * across the enterprise wall, nothing on this surface crosses — every one of
#   the seven id-addressed operations, aimed at the other enterprise's rows.


async def test_a_team_forms_by_consent_and_carries_a_share(shared_world):
    """A creates T, invites B, B accepts, A shares — and only then does B see it.

    The whole of D4 in one sequence, and the ordering is the assertion. B's
    ability to read the case is checked at three moments: before the invitation,
    while the invitation is pending, and after the accept. The middle one is the
    load-bearing check — "a pending invitation grants nothing" is the sentence
    the consent model rests on, and a route that created the membership at
    invite time would still pass a test that only looked at the ends.

    The case shared is the PRIVATE one, which every other test in this arm proves
    B cannot see. So the final read is not "a share works" but "the share A just
    consented to is exactly what changed", measured against the same row.
    """
    world = shared_world

    created = await as_owner(
        world,
        "POST",
        "/api/v1/teams",
        json={"name": f"consent-{_RUN}", "description": "formed by consent"},
    )
    assert created.status_code == 201, f"A cannot create a team: {created.text[:300]}"
    team_id = created.json()["team_id"]
    assert created.json()["enterprise_id"] == world.enterprise_id, (
        "a created team is parented by the enterprise the request is bound to; "
        f"got {created.json()}"
    )
    assert "organization_id" not in _keys(created.json()), (
        "a team names no organization — it may span them (ADR-017 D4): "
        f"{created.text[:300]}"
    )

    before = await as_teammate(world, "GET", f"/api/v1/teams/{team_id}/members")
    assert before.status_code == 404, (
        "a non-member could read the roster before being invited "
        f"({before.status_code}); a team is visible to the people in it"
    )

    invited = await as_owner(
        world,
        "POST",
        f"/api/v1/teams/{team_id}/invitations",
        json={"email": world.email_b},
    )
    assert invited.status_code == 201, f"A cannot invite B: {invited.text[:300]}"
    invitation = invited.json()
    invitation_id = invitation["invitation_id"]
    assert invitation["status"] == "pending"
    assert invitation["invited_user_id"] == world.user_b, (
        "the address resolved to an account in this enterprise, so the "
        f"invitation should name it: {invitation}"
    )

    pending = await as_teammate(world, "GET", f"/api/v1/teams/{team_id}/members")
    assert pending.status_code == 404, (
        "a PENDING invitation admitted B to the team; consent is the accept, "
        "and an offer must grant nothing"
    )

    listed = await as_teammate(world, "GET", "/api/v1/invitations")
    assert listed.status_code == 200, listed.text[:300]
    assert invitation_id in _ids(
        listed.json(), "invitation_id"
    ), f"B cannot see the invitation addressed to them: {listed.text[:400]}"
    assert team_id in _ids(listed.json(), "team_id")

    accepted = await as_teammate(
        world, "POST", f"/api/v1/invitations/{invitation_id}/accept"
    )
    assert accepted.status_code == 200, f"B cannot accept: {accepted.text[:300]}"
    assert accepted.json()["team_id"] == team_id

    roster = await as_teammate(world, "GET", f"/api/v1/teams/{team_id}/members")
    assert roster.status_code == 200, roster.text[:300]
    assert _ids(roster.json(), "user_id") == {world.user_a, world.user_b}

    # The offer is answered, so it is gone from B's list — not still on offer.
    after = await as_teammate(world, "GET", "/api/v1/invitations")
    assert invitation_id not in _ids(after.json(), "invitation_id")

    # A's private case: invisible now, and visible only because A consents next.
    hidden = await as_teammate(
        world, "GET", f"/api/v1/cases/{world.private_case.case_id}"
    )
    assert hidden.status_code == 404
    assert_no_private_content(hidden, "GET /api/v1/cases/<private> (pre-share)")

    shared = await as_owner(
        world,
        "POST",
        f"/api/v1/cases/{world.private_case.case_id}/team-shares",
        json={"team_id": team_id},
    )
    assert shared.status_code == 201, f"A cannot share to T: {shared.text[:300]}"

    visible = await as_teammate(
        world, "GET", f"/api/v1/cases/{world.private_case.case_id}"
    )
    assert visible.status_code == 200, (
        "the share to the team B just joined did not make the case readable: "
        f"{visible.text[:300]}"
    )
    assert PRIVATE_TITLE in visible.text


async def test_a_declined_invitation_creates_no_membership(shared_world):
    """Consent has two answers, and the second one is also a decision.

    Recorded rather than deleted — the admin's list is the record of who was
    offered a place and what they said — and it must not be re-answerable, or a
    "no" could be walked back by whoever holds the id.
    """
    world = shared_world
    created = await as_owner(
        world, "POST", "/api/v1/teams", json={"name": f"declined-{_RUN}"}
    )
    team_id = created.json()["team_id"]
    invited = await as_owner(
        world,
        "POST",
        f"/api/v1/teams/{team_id}/invitations",
        json={"email": world.email_b},
    )
    invitation_id = invited.json()["invitation_id"]

    declined = await as_teammate(
        world, "DELETE", f"/api/v1/invitations/{invitation_id}"
    )
    assert declined.status_code == 204, declined.text[:300]

    roster = await as_teammate(world, "GET", f"/api/v1/teams/{team_id}/members")
    assert roster.status_code == 404, "a decline created a membership"

    retry = await as_teammate(
        world, "POST", f"/api/v1/invitations/{invitation_id}/accept"
    )
    assert (
        retry.status_code in REFUSED
    ), f"a declined invitation was accepted afterwards ({retry.status_code})"

    # The admin sees the answer. Checked through the API rather than the row,
    # because the point is that the record reaches the person who made the offer.
    admin_view = await as_owner(world, "GET", f"/api/v1/teams/{team_id}/invitations")
    assert admin_view.status_code == 200, admin_view.text[:300]
    statuses = {row["invitation_id"]: row["status"] for row in admin_view.json()}
    assert statuses[invitation_id] == "revoked"


async def test_the_sole_member_of_a_team_takes_it_with_them(shared_world):
    """Leaving, and the two rules that are one rule.

    A team of one strands nobody, so its last member leaving soft-deletes it —
    and the proof is that the team stops appearing in ``GET /teams``, which is
    what feeds every share-to-team picker. A team with other members must keep
    an admin, so the same call is refused there.
    """
    world = shared_world
    solo = (
        await as_owner(world, "POST", "/api/v1/teams", json={"name": f"solo-{_RUN}"})
    ).json()["team_id"]
    shared_team = (
        await as_owner(world, "POST", "/api/v1/teams", json={"name": f"joint-{_RUN}"})
    ).json()["team_id"]
    invitation_id = (
        await as_owner(
            world,
            "POST",
            f"/api/v1/teams/{shared_team}/invitations",
            json={"email": world.email_b},
        )
    ).json()["invitation_id"]
    accepted = await as_teammate(
        world, "POST", f"/api/v1/invitations/{invitation_id}/accept"
    )
    assert accepted.status_code == 200, accepted.text[:300]

    listed = await as_owner(world, "GET", "/api/v1/teams")
    assert {solo, shared_team} <= _ids(
        listed.json(), "team_id"
    ), f"control: A is not in the teams A just created: {listed.text[:400]}"

    stuck = await as_owner(world, "DELETE", f"/api/v1/teams/{shared_team}/members/me")
    assert stuck.status_code == 409, (
        "the only admin left a team with other members still in it "
        f"({stuck.status_code}): {stuck.text[:300]}"
    )
    assert stuck.json()["reason"] == "last_admin_cannot_leave"

    gone = await as_owner(world, "DELETE", f"/api/v1/teams/{solo}/members/me")
    assert gone.status_code == 204, gone.text[:300]

    after = await as_owner(world, "GET", "/api/v1/teams")
    assert solo not in _ids(after.json(), "team_id"), (
        "the emptied team is still listed, so it is still in every "
        "share-to-team picker"
    )
    assert shared_team in _ids(after.json(), "team_id"), (
        "control: the team A could not leave vanished too, so the deletion "
        "above is not attributable to the leave"
    )


async def test_an_address_outside_the_enterprises_domain_can_never_be_invited(
    shared_world,
):
    """Rule 2, live. Nobody outside the domain can be offered a place.

    An address on another domain gets its own enterprise at sign-up (a company
    domain) or a private one (a consumer domain), so it can never land here —
    and the invitation is therefore refused at send time rather than created and
    left to fail later.
    """
    world = shared_world
    team_id = (
        await as_owner(world, "POST", "/api/v1/teams", json={"name": f"domain-{_RUN}"})
    ).json()["team_id"]

    refused_invite = await as_owner(
        world,
        "POST",
        f"/api/v1/teams/{team_id}/invitations",
        json={"email": f"outsider-{_RUN}@not-this-enterprise.com"},
    )

    assert refused_invite.status_code == 403, refused_invite.text[:300]
    assert refused_invite.json()["reason"] == ("address_outside_enterprise_domain")

    admin_view = await as_owner(world, "GET", f"/api/v1/teams/{team_id}/invitations")
    assert admin_view.json() == [], (
        "the refused invitation was written anyway; a route that answers 403 "
        f"and writes is the bug worth catching: {admin_view.text[:300]}"
    )


async def test_the_consent_surface_does_not_cross_the_enterprise_wall(wall_world):
    """Every id-addressed operation on the consent surface, aimed across E_A/E_B.

    A owns the team and the invitation here (both are created through the API,
    so A is genuinely their admin); B holds a valid token for E_B. Each call is
    the one A can make, made by B, and each must answer 404 — the read shape, so
    the id itself is not confirmed to name anything.

    The positive control runs first and on the same rows: if A cannot perform
    these calls either, every refusal below is attributable to a broken route
    rather than to the wall.
    """
    world = wall_world

    created = await as_a(world, "POST", "/api/v1/teams", json={"name": f"wall-{_RUN}"})
    assert created.status_code == 201, f"control: {created.text[:300]}"
    team_id = created.json()["team_id"]
    invited = await as_a(
        world,
        "POST",
        f"/api/v1/teams/{team_id}/invitations",
        json={"email": f"newhire-{_RUN}@example.com"},
    )
    assert invited.status_code == 201, f"control: {invited.text[:300]}"
    invitation_id = invited.json()["invitation_id"]

    control = await as_a(world, "GET", f"/api/v1/teams/{team_id}/members")
    assert (
        control.status_code == 200
    ), f"control: A cannot read A's own roster: {control.text[:300]}"
    control_list = await as_a(world, "GET", f"/api/v1/teams/{team_id}/invitations")
    assert control_list.status_code == 200 and invitation_id in _ids(
        control_list.json(), "invitation_id"
    ), f"control: A cannot list A's own invitations: {control_list.text[:300]}"

    for method, path in (
        ("GET", f"/api/v1/teams/{team_id}/members"),
        ("GET", f"/api/v1/teams/{team_id}/invitations"),
        ("DELETE", f"/api/v1/teams/{team_id}/members/me"),
        ("DELETE", f"/api/v1/teams/{team_id}/invitations/{invitation_id}"),
        ("POST", f"/api/v1/invitations/{invitation_id}/accept"),
        ("DELETE", f"/api/v1/invitations/{invitation_id}"),
    ):
        response = await as_b(world, method, path)
        assert response.status_code == 404, (
            f"{method} {path} answered {response.status_code} to the other "
            f"enterprise; it must be indistinguishable from an absent id: "
            f"{response.text[:300]}"
        )

    # Nothing leaked into B's own view of the world, and nothing was written.
    b_invitations = await as_b(world, "GET", "/api/v1/invitations")
    assert b_invitations.status_code == 200
    assert invitation_id not in b_invitations.text
    b_teams = await as_b(world, "GET", "/api/v1/teams")
    assert team_id not in b_teams.text

    after = await as_a(world, "GET", f"/api/v1/teams/{team_id}/invitations")
    assert [row["status"] for row in after.json()] == ["pending"], (
        "a refused call still changed the invitation's state: " f"{after.text[:300]}"
    )
    roster = await as_a(world, "GET", f"/api/v1/teams/{team_id}/members")
    assert _ids(roster.json(), "user_id") == {
        world.a.user_id
    }, f"a refused call still changed the roster: {roster.text[:300]}"


async def test_an_account_anchored_elsewhere_is_refused_exactly_as_a_stranger_is(
    wall_world,
):
    """Rule 3's second half, and the leak it exists to close.

    B's address is on E_A's OWN domain — the seeded users all are — while B's
    account is anchored to E_B. So the only thing separating "invite B" from
    "invite an address on a foreign domain" is a fact about where somebody's
    account lives, and the two answers must be byte-identical. If they diverge,
    ``POST /teams/{id}/invitations`` becomes an account-existence oracle for the
    enterprise's domain, available to anybody who can create a team — which is
    everybody.

    Compared as whole response bodies rather than by reason slug: a message that
    named the account would leak exactly as loudly as a different slug.
    """
    world = wall_world
    team_id = (
        await as_a(world, "POST", "/api/v1/teams", json={"name": f"oracle-{_RUN}"})
    ).json()["team_id"]

    elsewhere = await as_a(
        world,
        "POST",
        f"/api/v1/teams/{team_id}/invitations",
        json={"email": f"{world.b.user_id}@example.com"},
    )
    stranger = await as_a(
        world,
        "POST",
        f"/api/v1/teams/{team_id}/invitations",
        json={"email": f"nobody-{_RUN}@another-company.com"},
    )

    assert elsewhere.status_code == 403, elsewhere.text[:300]
    assert stranger.status_code == elsewhere.status_code
    assert stranger.json() == elsewhere.json(), (
        "an address whose account is anchored to another enterprise is "
        "distinguishable from one that could never join: "
        f"{elsewhere.text[:200]} vs {stranger.text[:200]}"
    )
    assert elsewhere.json()["reason"] == ("address_outside_enterprise_domain")
    assert world.b.user_id not in elsewhere.text

    # And no row was written for either, so a later sign-up cannot resolve one.
    listed = await as_a(world, "GET", f"/api/v1/teams/{team_id}/invitations")
    assert listed.json() == [], listed.text[:300]


#: The id prefixes every world builds its rows under. Kept beside the residue
#: check rather than inside it: the builders derive their ids from these, so a
#: prefix that changes in one place and not the other is a check aimed at
#: nothing.
PROBE_ENTERPRISE_PREFIX = "ent_"
PROBE_USER_PREFIXES = ("user_a_", "user_b_", "user_op_", "user_sa_", "user_sb_")
PROBE_ORG_PREFIXES = ("org_x_", "org_y_")
PROBE_TEAM_PREFIXES = ("team_a_", "team_b_", "team_t_", "team_ao_", "team_bo_")


def test_the_probe_left_no_rows_behind(probe_app):
    """Nothing this module seeded may outlive it. UNMARKED, and LAST.

    Unmarked because it is the one assertion here that must never be xfailed.
    Every world-backed test carries a strict xfail, and an xfail swallows a
    teardown failure exactly as it swallows the assertion failure it was written
    for — so once the worlds do build, a teardown that raised half way through
    would leave enterprises, users and teams in the database and every test in
    this file would still report ``xfailed``. The `-m postgres` lane runs
    siblings that count rows against this same database; they would go red, and
    the module that caused it would look green.

    Last in the file because pytest runs tests in definition order, so by the
    time this executes every world in the module has been built and torn down.
    It passes today for the honest reason that no world is built at all, and it
    starts doing real work on the day the schema gate goes quiet — which is the
    day the risk it guards against begins.

    Read as the SUPERUSER: a residue check under RLS would report "clean" for
    rows it simply could not see.

    One row is deliberately NOT counted: the default test enterprise
    ``seed_users`` creates as its parent (``tests.utils.DEFAULT_TEST_ENTERPRISE_ID``).
    It is idempotent scaffolding shared with every other module in the suite, and
    deleting it is how you break them. The probe's own enterprises all carry the
    ``ent_`` prefix, which is what this looks for.
    """

    async def leftovers() -> dict[str, list[str]]:
        engine = create_async_engine(probe_app.superuser_url, future=True)
        try:
            async with engine.connect() as conn:
                found: dict[str, list[str]] = {}
                for label, table, column, prefixes in (
                    (
                        "enterprises",
                        "enterprises",
                        "enterprise_id",
                        (PROBE_ENTERPRISE_PREFIX,),
                    ),
                    ("users", "users", "user_id", PROBE_USER_PREFIXES),
                    (
                        "organizations",
                        "organizations",
                        "organization_id",
                        PROBE_ORG_PREFIXES,
                    ),
                    ("teams", "teams", "team_id", PROBE_TEAM_PREFIXES),
                ):
                    rows: list[str] = []
                    for prefix in prefixes:
                        # ``LIKE :p`` with the wildcard bound into the VALUE, so
                        # the underscores in these prefixes stay literal without
                        # an ESCAPE clause to get wrong.
                        rows.extend(
                            (
                                await conn.execute(
                                    text(
                                        f"SELECT {column} FROM {table} "
                                        f"WHERE {column} LIKE :p"
                                    ),
                                    {"p": prefix.replace("_", r"\_") + "%"},
                                )
                            ).scalars()
                        )
                    if rows:
                        found[label] = sorted(rows)
                return found
        finally:
            await engine.dispose()

    residue = asyncio.run(leftovers())
    assert not residue, (
        "this module left rows behind; a world teardown did not complete, and "
        "the strict xfail on every world-backed test hid it: "
        + "; ".join(f"{table}: {ids}" for table, ids in sorted(residue.items()))
    )
