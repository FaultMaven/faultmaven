"""Round-trip the PostgreSQL case repository against a REAL PostgreSQL.

This is the test that would have caught the ``:name::jsonb`` bind-drop bug
(#441): it executes ``PostgreSQLHybridCaseRepository``'s actual INSERT/UPDATE
SQL — every JSONB and timestamptz cast — against a live PostgreSQL and reads
the rows back. The SQLite and mocked-session suites cannot catch that class
because this repository runs ONLY on PostgreSQL (SQLite uses a different
repo) and the defect lives in how SQLAlchemy/asyncpg bind the casts, which a
mocked session never exercises.

It is skipped unless ``DATABASE_URL`` points at PostgreSQL, so the default
SQLite dev/CI flow is unaffected. CI provides a ``postgres`` service and runs
``alembic upgrade head`` before this suite (see the ``test-postgres`` job in
.github/workflows/ci-cd.yml).

Run locally:

    docker run -d -e POSTGRES_PASSWORD=pw -p 5432:5432 postgres:16
    export DATABASE_URL=postgresql+asyncpg://postgres:pw@localhost:5432/postgres
    .venv/bin/alembic upgrade head
    .venv/bin/pytest tests/integration/test_postgresql_repository_roundtrip.py -v
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from faultmaven.modules.case.domain.models.case import Case
from faultmaven.modules.case.domain.models.causal import (
    CausalEdge,
    CausalNode,
    InterventionQuadrant,
    NodeEvidenceLink,
    NodeState,
    NodeType,
    ValidationMethod,
)
from faultmaven.modules.case.domain.models.evidence import (
    CaseEntity,
    EntityType,
    Evidence,
    EvidenceCategory,
    EvidenceSourceType,
    EvidenceStance,
    UploadedFile,
)
from faultmaven.modules.case.domain.models.hypothesis import (
    Hypothesis,
    HypothesisCategory,
    HypothesisGenerationMode,
)
from faultmaven.modules.case.domain.models.lifecycle import CaseState
from faultmaven.modules.case.domain.models.problem import InquiryData
from faultmaven.modules.case.domain.models.solution import Solution, SolutionType
from faultmaven.modules.case.domain.owned_models.report import (
    CaseReport,
    ReportStatus,
    ReportType,
)
from faultmaven.modules.case.infrastructure.postgresql_hybrid_case_repository.repository import (
    PostgreSQLHybridCaseRepository,
)
from tests.integration.modules.case.case_roundtrip_guard import (
    assert_every_field_round_trips,
    roundtrip_fixtures,
)
from tests.integration.security.conftest import (
    _execute,
    alembic_on,
    database_of_its_own,
)
from tests.utils import pg_tenant, seed_users

pytestmark = [
    pytest.mark.integration,
    pytest.mark.postgres,
    pytest.mark.skipif(
        not os.environ.get("DATABASE_URL", "").startswith("postgresql"),
        reason="PostgreSQL-only; set DATABASE_URL to a PG instance to run.",
    ),
]


@pytest.fixture
async def pg_engine():
    """Async engine bound to the PostgreSQL under test.

    Assumes the schema already exists (CI runs ``alembic upgrade head``
    first). Verifies the dialect is actually PostgreSQL so this never
    silently runs against the wrong backend.
    """
    engine = create_async_engine(os.environ["DATABASE_URL"], future=True)
    assert engine.dialect.name == "postgresql", (
        "This suite must run against PostgreSQL; "
        f"got dialect={engine.dialect.name!r}"
    )
    yield engine
    await engine.dispose()


@pytest.fixture
async def tenant():
    """An enterprise of the test's own and an owner anchored in it, deleted with
    every row the test wrote under it (``pg_tenant``, #2414).

    The test's other users are seeded in that enterprise too, so they go with
    it. Left behind, they were not a private mess: the two-enterprise probe's
    residue check greps the ``ent_`` prefix, and a teardown that diffed the
    enterprise table around the test also took a parallel worker's.
    """
    async with pg_tenant(os.environ["DATABASE_URL"], "rt") as tenant:
        yield tenant


@pytest.fixture
async def pg_repo(tenant):
    """A PostgreSQLHybridCaseRepository on a real PG session, in the test's
    ``tenant``."""
    async with tenant.factory() as session:
        # Sanity: the factory-style detection must agree this is PG, or the
        # cast helper would silently emit SQLite-style bare placeholders.
        repo = PostgreSQLHybridCaseRepository(session)
        assert repo._is_pg is True
        yield repo


def _make_case(enterprise_id: str, user_id: str) -> Case:
    """A case whose JSONB columns are all non-trivially populated, so a
    dropped/again-broken cast surfaces as a real read-back mismatch.

    Scoped by the ENTERPRISE (ADR-017 D1) — ``cases.enterprise_id`` is the
    isolation key and carries the FK to ``enterprises``, so an organization id
    here is a foreign-key violation rather than a mis-scoped row.
    """
    return Case(
        case_id=f"case_{uuid4().hex[:12]}",
        user_id=user_id,
        enterprise_id=enterprise_id,
        title="PG round-trip case",
        description="Exercises JSONB + timestamptz casts on real PostgreSQL",
        state=CaseState.INVESTIGATING,
        inquiry=InquiryData(
            proposed_problem_statement="DB connections time out under load",
            problem_statement_confirmed=True,
        ),
    )


@pytest.mark.asyncio
async def test_case_save_roundtrip_with_jsonb_columns(pg_repo, tenant):
    """save() executes the cases UPDATE/INSERT (8 JSONB casts) plus
    evidence/uploaded_files/messages inserts (more JSONB casts) on real PG,
    then get() reads them back. The ``:name::jsonb`` bug made every one of
    these writes raise 'syntax error at or near ":"'."""
    session = pg_repo.db
    enterprise_id = tenant.enterprise_id
    user_id = f"user_{uuid4().hex[:8]}"
    await seed_users(session, [user_id], enterprise_id=enterprise_id)

    case = _make_case(enterprise_id, user_id)
    file_id = f"file_{uuid4().hex[:12]}"
    case.uploaded_files.append(
        UploadedFile(
            file_id=file_id,
            filename="app.log",
            size_bytes=2048,
            content_type="text/plain",
            uploaded_at_turn=1,
            uploaded_by=user_id,
            upload_source="file_upload",
            summary="timeouts",
            structural_index="ERROR: timeout",
            data_type="logs",
            # tz-aware coverage window — the exact shape that 500'd the cluster
            # case-save. uploaded_files.coverage_*_ts is TIMESTAMPTZ (migration 022
            # widens the naive TIMESTAMP that migration 010 created); a naive column
            # makes asyncpg's naive codec reject the offset-aware datetime on PG.
            coverage_start_ts=datetime(2026, 6, 13, 10, 0, 0, tzinfo=timezone.utc),
            coverage_end_ts=datetime(2026, 6, 13, 10, 30, 0, tzinfo=timezone.utc),
        )
    )
    case.evidence.append(
        Evidence(
            evidence_id=f"ev_{uuid4().hex[:12]}",
            category=EvidenceCategory.SYMPTOM_EVIDENCE,
            primary_purpose="symptom_verified",
            summary="connection timeouts in the log",
            extract="ERROR: timeout after 30s",
            source_type=EvidenceSourceType.LOGS,
            source_file_id=file_id,
            collected_by=user_id,
            collected_at_turn=1,
            # TagsArray binds a Python list on PG, so advances_milestones is
            # VARCHAR(50)[] (migration 022 widens the TEXT that migration 009
            # created); a TEXT column makes asyncpg reject the bound list. Exercises
            # that bind.
            advances_milestones=["symptom_verified"],
        )
    )

    # case.messages is List[Dict] with an ISO-STRING created_at (exactly how
    # the live turn flow populates it). save() -> _upsert_messages binds this
    # to the timestamptz column; a bare str raises asyncpg DataError (the
    # case-save 500 on the cluster) unless the repo coerces it to a datetime.
    case.messages.append(
        {
            "message_id": f"msg_{uuid4().hex[:12]}",
            "turn_number": 1,
            "role": "user",
            "content": "how to fix the timeout?",
            "created_at": "2026-06-13T10:15:30.123456+00:00",
            "metadata": {},
        }
    )

    saved = await pg_repo.save(case)
    assert saved.version == 1

    fetched = await pg_repo.get(case.case_id)
    assert fetched is not None
    # JSONB round-tripped from the `inquiry` column, not stored as a literal
    # ':inquiry::jsonb' string (which is exactly what the bug produced).
    assert fetched.inquiry.problem_statement_confirmed is True
    assert fetched.inquiry.proposed_problem_statement == (
        "DB connections time out under load"
    )
    assert len(fetched.evidence) == 1
    assert fetched.evidence[0].source_file_id == file_id
    # advances_milestones (TagsArray -> varchar[] on PG) round-trips; a non-empty
    # list bound to a TEXT column would raise asyncpg DataError (column is
    # VARCHAR(50)[] per migration 022).
    assert fetched.evidence[0].advances_milestones == ["symptom_verified"]
    # The tz-aware coverage window round-tripped (columns are TIMESTAMPTZ, not
    # the naive TIMESTAMP that raised asyncpg DataError on the cluster save).
    saved_file = next(f for f in fetched.uploaded_files if f.file_id == file_id)
    assert saved_file.coverage_start_ts == datetime(
        2026, 6, 13, 10, 0, 0, tzinfo=timezone.utc
    )
    assert saved_file.coverage_end_ts == datetime(
        2026, 6, 13, 10, 30, 0, tzinfo=timezone.utc
    )
    # The string-timestamped message persisted (timestamptz coercion worked).
    persisted = await pg_repo.get_messages(case.case_id)
    assert any(m.get("content") == "how to fix the timeout?" for m in persisted)


#: The six columns an uploaded file round-trips: every one set, and the two
#: optional ones NULL (#2230).
_ALL_FIELDS = dict(
    filename="integration_test.log",
    size_bytes=4096,
    content_type="text/plain",
    uploaded_at_turn=3,
    upload_source="paste",
    storage_ref="cases/integration.log",
)
_NULL_OPTIONAL = {
    **_ALL_FIELDS,
    "filename": "pending.log",
    "content_type": None,
    "storage_ref": None,
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields", [_ALL_FIELDS, _NULL_OPTIONAL], ids=["all-fields", "null-optional"]
)
async def test_uploaded_file_fields_roundtrip(pg_repo, tenant, fields):
    """A file saved with its case loads back with each of the six fields as
    written, a NULL ``storage_ref`` and ``content_type`` included."""
    session = pg_repo.db
    enterprise_id = tenant.enterprise_id
    user_id = f"user_{uuid4().hex[:8]}"
    await seed_users(session, [user_id], enterprise_id=enterprise_id)
    case = _make_case(enterprise_id, user_id)
    case.uploaded_files.append(
        UploadedFile(file_id=f"file_{uuid4().hex[:12]}", **fields)
    )

    await pg_repo.save(case)

    (loaded,) = (await pg_repo.get(case.case_id)).uploaded_files
    assert {name: getattr(loaded, name) for name in fields} == fields


@pytest.mark.asyncio
async def test_upsert_case_entities_roundtrip(pg_repo, tenant):
    """upsert_case_entities() is a standalone path NOT reached by save() — it
    is the 4th org-id-subquery site, and the one whose enclosing text() was
    newly converted to an f-string. Exercise it directly so the
    AmbiguousParameterError fix (and the f-string conversion) is validated."""
    session = pg_repo.db
    enterprise_id = tenant.enterprise_id
    user_id = f"user_{uuid4().hex[:8]}"
    await seed_users(session, [user_id], enterprise_id=enterprise_id)

    # The entity FK-references an evidence row, so save a case with one first.
    case = _make_case(enterprise_id, user_id)
    file_id = f"file_{uuid4().hex[:12]}"
    evidence_id = f"ev_{uuid4().hex[:12]}"
    case.uploaded_files.append(
        UploadedFile(
            file_id=file_id,
            filename="app.log",
            size_bytes=512,
            content_type="text/plain",
            uploaded_at_turn=1,
            uploaded_by=user_id,
            upload_source="file_upload",
            summary="s",
            structural_index="ERROR: timeout from 10.0.0.5",
            data_type="logs",
        )
    )
    case.evidence.append(
        Evidence(
            evidence_id=evidence_id,
            category=EvidenceCategory.SYMPTOM_EVIDENCE,
            primary_purpose="symptom_verified",
            summary="timeout referencing host 10.0.0.5",
            extract="ERROR: timeout from 10.0.0.5",
            source_type=EvidenceSourceType.LOGS,
            source_file_id=file_id,
            collected_by=user_id,
            collected_at_turn=1,
        )
    )
    await pg_repo.save(case)

    # The actual path under test: the case_entities INSERT with the reused
    # :case_id org-id subquery.
    await pg_repo.upsert_case_entities(
        case.case_id,
        evidence_id,
        [
            CaseEntity(
                case_id=case.case_id,
                entity_type=EntityType.IP,
                entity_value="10.0.0.5",
                evidence_id=evidence_id,
                mention_count=2,
                in_error_context=True,
            )
        ],
    )

    found = await pg_repo.find_entity(case.case_id, "10.0.0.5")
    assert len(found) == 1
    assert found[0].entity_type == EntityType.IP
    assert found[0].mention_count == 2


@pytest.mark.asyncio
async def test_add_message_roundtrip(pg_repo, tenant):
    """add_message() exercises the case_messages metadata JSONB cast."""
    session = pg_repo.db
    enterprise_id = tenant.enterprise_id
    user_id = f"user_{uuid4().hex[:8]}"
    await seed_users(session, [user_id], enterprise_id=enterprise_id)
    case = _make_case(enterprise_id, user_id)
    await pg_repo.save(case)

    # created_at is an ISO STRING here, exactly as the live turn flow passes
    # it — asyncpg rejects a str for the timestamptz column unless the repo
    # coerces it to a datetime (the case-save 500 on the cluster). A datetime
    # would have hidden the bug, so the string form is the regression guard.
    ok = await pg_repo.add_message(
        case.case_id,
        {
            "message_id": f"msg_{uuid4().hex[:12]}",
            "turn_number": 1,
            "role": "user",
            "content": "the API returns 500",
            "created_at": "2026-06-13T10:15:30.123456+00:00",
            "metadata": {"client": "copilot"},
        },
    )
    assert ok is True
    messages = await pg_repo.get_messages(case.case_id)
    assert any(m.get("content") == "the API returns 500" for m in messages)


@pytest.mark.asyncio
async def test_get_returns_messages_interleaved_by_created_at(pg_repo, tenant):
    """get() must return case.messages interleaved by created_at, not grouped by role.

    Regression for the Slack/PG transcript bug: aggregating messages with
    ``json_agg(DISTINCT jsonb_build_object(...))`` over the joined table makes
    PostgreSQL sort the jsonb objects shortest-key-first — i.e. by ``role`` (the
    4-char key) — so it returned every 'assistant' message before every 'user'
    message, and the dashboard's client-side turn counter labelled the leading
    block "Turn 0". The fix aggregates via a correlated subquery with an explicit
    ``ORDER BY created_at``. SQLite never hit this (it already ORDER BYs).
    """
    session = pg_repo.db
    enterprise_id = tenant.enterprise_id
    user_id = f"user_{uuid4().hex[:8]}"
    await seed_users(session, [user_id], enterprise_id=enterprise_id)
    case = _make_case(enterprise_id, user_id)
    await pg_repo.save(case)

    # Interleaved in time (user, assistant, user, assistant). If the aggregate
    # grouped by role it would come back [assistant, assistant, user, user].
    turns = [
        ("user", "rq1", "2026-06-13T10:00:00+00:00", 1),
        ("assistant", "ra1", "2026-06-13T10:01:00+00:00", 1),
        ("user", "rq2", "2026-06-13T10:02:00+00:00", 2),
        ("assistant", "ra2", "2026-06-13T10:03:00+00:00", 2),
    ]
    for role, content, created_at, turn in turns:
        ok = await pg_repo.add_message(
            case.case_id,
            {
                "message_id": f"msg_{uuid4().hex[:12]}",
                "turn_number": turn,
                "role": role,
                "content": content,
                "created_at": created_at,
                "metadata": {},
            },
        )
        assert ok is True

    fetched = await pg_repo.get(case.case_id)
    mine = [
        m for m in fetched.messages if m.get("content") in {"rq1", "ra1", "rq2", "ra2"}
    ]
    roles = [m.get("role") for m in mine]
    assert roles == [
        "user",
        "assistant",
        "user",
        "assistant",
    ], f"transcript not interleaved by created_at (role-grouped regression?): {roles}"


@pytest.mark.asyncio
async def test_search_by_case_id_and_title_scoped_to_user(pg_repo, tenant):
    """search() finds cases by case_id AND title, scoped to the caller.

    Regression: the query used ``SELECT DISTINCT c.case_id, … ORDER BY rank,
    c.updated_at`` — PostgreSQL rejects that ("for SELECT DISTINCT, ORDER BY
    expressions must appear in select list"), the service swallowed the error
    and returned ``[]``, so ALL search (title and case-id) silently returned
    nothing. Also guards user-scoping: it must happen in SQL, not after LIMIT.
    """
    session = pg_repo.db
    enterprise_id = tenant.enterprise_id
    u1 = f"user_{uuid4().hex[:8]}"
    u2 = f"user_{uuid4().hex[:8]}"
    await seed_users(session, [u1, u2], enterprise_id=enterprise_id)

    mine = _make_case(enterprise_id, u1)
    other = _make_case(enterprise_id, u2)
    # Same title, different owner — the scoping must come from SQL, not text.
    object.__setattr__(mine, "title", "Redis eviction storm")
    object.__setattr__(other, "title", "Redis eviction storm")
    await pg_repo.save(mine)
    await pg_repo.save(other)

    # by case_id (the ILIKE branch + the DISTINCT/ORDER BY fix)
    by_id, _ = await pg_repo.search(query=mine.case_id, user_id=u1)
    assert [c.case_id for c in by_id] == [mine.case_id]

    # by title, scoped: u1 sees only their own, not u2's same-titled case
    by_title, _ = await pg_repo.search(query="Redis eviction", user_id=u1)
    ids = [c.case_id for c in by_title]
    assert mine.case_id in ids
    assert other.case_id not in ids


@pytest.mark.asyncio
async def test_source_roundtrips_and_filters(pg_repo, tenant):
    """cases.source (ADR-012) persists through save()/get() and filters in list()."""
    session = pg_repo.db
    enterprise_id = tenant.enterprise_id
    user_id = f"user_{uuid4().hex[:8]}"
    await seed_users(session, [user_id], enterprise_id=enterprise_id)

    copilot_case = _make_case(enterprise_id, user_id)  # default source='copilot'
    slack_case = _make_case(enterprise_id, user_id)
    object.__setattr__(slack_case, "source", "slack")
    await pg_repo.save(copilot_case)
    await pg_repo.save(slack_case)

    # Round-trip: source survives save -> get.
    fetched = await pg_repo.get(slack_case.case_id)
    assert fetched.source == "slack"
    assert (await pg_repo.get(copilot_case.case_id)).source == "copilot"

    # list(source=...) filters on the column.
    slack_only, _ = await pg_repo.list(user_id=user_id, source="slack")
    ids = [c.case_id for c in slack_only]
    assert slack_case.case_id in ids
    assert copilot_case.case_id not in ids


@pytest.mark.asyncio
async def test_add_report_roundtrip_with_timestamptz(pg_repo, tenant):
    """add_report() exercises the reports metadata (JSONB) AND
    generated_at/updated_at (TIMESTAMPTZ) casts — the timestamptz arm of the
    same bug class."""
    session = pg_repo.db
    enterprise_id = tenant.enterprise_id
    user_id = f"user_{uuid4().hex[:8]}"
    await seed_users(session, [user_id], enterprise_id=enterprise_id)
    case = _make_case(enterprise_id, user_id)
    await pg_repo.save(case)

    report = CaseReport(
        report_id=f"report_{uuid4().hex[:12]}",
        case_id=case.case_id,
        report_type=ReportType.RESOLUTION_SUMMARY,
        title="Resolution summary",
        content="# Summary\n\nFixed the pool size.",
        format="markdown",
        generation_status=ReportStatus.COMPLETED,
        generated_at="2026-06-12T10:30:00Z",
        generation_time_ms=1500,
        is_current=True,
        version=1,
        linked_to_closure=False,
    )
    # add_report returns the input object, so don't assert on it (tautology);
    # the real check is the read-back from PostgreSQL.
    await pg_repo.add_report(report)

    fetched = await pg_repo.get_report(report.report_id)
    assert fetched is not None
    assert fetched.title == "Resolution summary"
    assert fetched.generation_status == ReportStatus.COMPLETED


@pytest.mark.asyncio
async def test_causal_graph_roundtrip(pg_repo, tenant):
    """Round-trip the causal graph on real PG (the 1d slice): causal_nodes +
    causal_edges (incl. an AND-group) + the causal_node_evidence junction, plus
    the chain-header fields on hypotheses (root_node_id/path) and the node/
    quadrant linkage on solutions. Exercises the JSONB ``path`` cast and the
    FK ordering (nodes before edges/hypotheses/solutions; node-evidence after
    evidence)."""
    session = pg_repo.db
    enterprise_id = tenant.enterprise_id
    user_id = f"user_{uuid4().hex[:8]}"
    await seed_users(session, [user_id], enterprise_id=enterprise_id)

    case = _make_case(enterprise_id, user_id)
    file_id = f"file_{uuid4().hex[:12]}"

    # Evidence the node-evidence junction can FK to: file-backed, like all
    # submitted evidence, so the file it names is on the case (#1930).
    case.uploaded_files.append(
        UploadedFile(
            file_id=file_id,
            filename="psql.log",
            size_bytes=64,
            uploaded_at_turn=2,
        )
    )
    ev_id = f"ev_{uuid4().hex[:12]}"
    case.evidence.append(
        Evidence(
            evidence_id=ev_id,
            category=EvidenceCategory.CAUSAL_EVIDENCE,
            primary_purpose="root_cause",
            summary="psql from the migration pod times out connecting to :5432",
            source_type=EvidenceSourceType.LOGS,
            source_file_id=file_id,
            collected_by=user_id,
            collected_at_turn=2,
        )
    )

    # Build the graph: D <- intermediate <- (root AND co-cause).
    d = CausalNode(
        statement="Deploy to on-prem job fails",
        node_type=NodeType.PROBLEM,
        generated_at_turn=0,
    )
    inter = CausalNode(
        statement="migration pod connection to postgres times out",
        node_type=NodeType.INTERMEDIATE,
        node_state=NodeState.VALIDATED,
        validation_method=ValidationMethod.EMPIRICAL,
        category=HypothesisCategory.NETWORK,
        generated_at_turn=2,
        evidence_links=[
            NodeEvidenceLink(
                evidence_id=ev_id,
                stance=EvidenceStance.SUPPORTS,
                reasoning="timeout signature observed",
                stance_confidence=0.9,
                linked_at_turn=2,
            )
        ],
    )
    root = CausalNode(
        statement="NetworkPolicy denies ingress to postgres on 5432",
        node_type=NodeType.ROOT,
        node_state=NodeState.VALIDATED,
        validation_method=ValidationMethod.EMPIRICAL,
        actionable=True,
        category=HypothesisCategory.NETWORK,
        generated_at_turn=3,
    )
    co_cause = CausalNode(
        statement="migration Job has an aggressive connect deadline",
        node_type=NodeType.INTERMEDIATE,
        category=HypothesisCategory.CONFIG,
        generated_at_turn=3,
    )
    case.causal_nodes = {n.node_id: n for n in (d, inter, root, co_cause)}
    # root AND co_cause -> intermediate (co-necessary, shared and_group); then
    # intermediate -> D.
    case.causal_edges = [
        CausalEdge(
            cause_node_id=root.node_id,
            effect_node_id=inter.node_id,
            and_group="g1",
            created_at_turn=3,
        ),
        CausalEdge(
            cause_node_id=co_cause.node_id,
            effect_node_id=inter.node_id,
            and_group="g1",
            created_at_turn=3,
        ),
        CausalEdge(
            cause_node_id=inter.node_id,
            effect_node_id=d.node_id,
            created_at_turn=2,
        ),
    ]

    # Chain header on a hypothesis + intervention linkage on a solution.
    hyp = Hypothesis(
        statement="NetworkPolicy blocks the migration connection",
        category=HypothesisCategory.NETWORK,
        generation_mode=HypothesisGenerationMode.SYSTEMATIC,
        generated_at_turn=3,
        rationale="timeout signature points at reachability",
        root_node_id=root.node_id,
        path=[root.node_id, inter.node_id, d.node_id],
    )
    case.hypotheses[hyp.hypothesis_id] = hyp
    case.solutions.append(
        Solution(
            solution_type=SolutionType.CONFIG_CHANGE,
            title="Add an ingress from-clause to the NetworkPolicy",
            immediate_action="patch the NetworkPolicy to allow ingress on 5432",
            node_id=root.node_id,
            quadrant=InterventionQuadrant.REMEDIATION,
        )
    )

    await pg_repo.save(case)
    fetched = await pg_repo.get(case.case_id)
    assert fetched is not None

    # Nodes round-tripped, with per-node empirical state intact.
    assert len(fetched.causal_nodes) == 4
    fr = fetched.causal_nodes[root.node_id]
    assert fr.node_type == NodeType.ROOT
    assert fr.node_state == NodeState.VALIDATED
    assert fr.validation_method == ValidationMethod.EMPIRICAL
    assert fr.actionable is True
    fi = fetched.causal_nodes[inter.node_id]
    assert fi.node_state == NodeState.VALIDATED
    # Node-scoped evidence link survived the junction.
    assert len(fi.evidence_links) == 1
    assert fi.evidence_links[0].evidence_id == ev_id
    assert fi.evidence_links[0].stance == EvidenceStance.SUPPORTS

    # Edges round-tripped, AND-group preserved (two edges into `inter`).
    assert len(fetched.causal_edges) == 3
    and_edges = [
        e
        for e in fetched.causal_edges
        if e.effect_node_id == inter.node_id and e.and_group == "g1"
    ]
    assert len(and_edges) == 2

    # Chain header + solution linkage.
    fh = fetched.hypotheses[hyp.hypothesis_id]
    assert fh.root_node_id == root.node_id
    assert fh.path == [root.node_id, inter.node_id, d.node_id]
    fs = fetched.solutions[0]
    assert fs.node_id == root.node_id
    assert fs.quadrant == InterventionQuadrant.REMEDIATION


async def test_pruned_causal_graph_does_not_resurrect(pg_repo, tenant):
    """On real PG: a node/edge removed in memory (e.g. a bridge stub GC'd by a
    hypothesis re-root) must be deleted from the DB on save, not survive the
    additive upsert and resurrect on the next load. Covers both a stale node and
    a stale edge whose endpoints both survive (not caught by the FK cascade)."""
    session = pg_repo.db
    enterprise_id = tenant.enterprise_id
    user_id = f"user_{uuid4().hex[:8]}"
    await seed_users(session, [user_id], enterprise_id=enterprise_id)

    case = _make_case(enterprise_id, user_id)
    d = CausalNode(
        statement="Checkout returns 500s",
        node_type=NodeType.PROBLEM,
        generated_at_turn=0,
    )
    stub = CausalNode(
        statement="config drift on the gateway",
        node_type=NodeType.ROOT,
        generated_at_turn=1,
    )
    root = CausalNode(
        statement="a leaked database connection",
        node_type=NodeType.ROOT,
        generated_at_turn=2,
    )
    inter = CausalNode(
        statement="the connection pool is exhausted",
        node_type=NodeType.INTERMEDIATE,
        generated_at_turn=2,
    )
    case.causal_nodes = {n.node_id: n for n in (d, stub, root, inter)}
    shortcut = CausalEdge(
        cause_node_id=root.node_id, effect_node_id=d.node_id, created_at_turn=2
    )
    case.causal_edges = [
        CausalEdge(
            cause_node_id=stub.node_id, effect_node_id=d.node_id, created_at_turn=1
        ),
        CausalEdge(
            cause_node_id=root.node_id,
            effect_node_id=inter.node_id,
            created_at_turn=2,
        ),
        CausalEdge(
            cause_node_id=inter.node_id, effect_node_id=d.node_id, created_at_turn=2
        ),
        shortcut,  # root->D direct edge; both endpoints survive the prune below
    ]
    await pg_repo.save(case)
    fetched = await pg_repo.get(case.case_id)
    assert len(fetched.causal_nodes) == 4
    assert len(fetched.causal_edges) == 4

    # GC the stub node (+ its edge) and drop the surviving-endpoint shortcut edge.
    del fetched.causal_nodes[stub.node_id]
    fetched.causal_edges = [
        e
        for e in fetched.causal_edges
        if e.cause_node_id != stub.node_id and e.edge_id != shortcut.edge_id
    ]
    await pg_repo.save(fetched)

    reloaded = await pg_repo.get(case.case_id)
    assert stub.node_id not in reloaded.causal_nodes  # did NOT resurrect
    assert len(reloaded.causal_nodes) == 3
    assert len(reloaded.causal_edges) == 2
    assert all(e.cause_node_id != stub.node_id for e in reloaded.causal_edges)
    assert all(e.edge_id != shortcut.edge_id for e in reloaded.causal_edges)


@pytest.mark.asyncio
async def test_list_pagination_and_include_empty_soundness_pg(pg_repo, tenant):
    """PG parity for the case-list pagination contract (cloud path).

    Mirrors the SQLite behavioral test: on a REAL PostgreSQL, limit/offset
    paginate and ``include_empty`` is pushed into the WHERE clause so the
    COUNT and the paginated SELECT stay consistent. The signature-parity unit
    test proves every impl DECLARES include_empty; this proves PG actually
    EXCLUDES empties from both the count and every page (the "SQLite/PG
    parity" claim, verified against the backend cloud runs on).
    """
    session = pg_repo.db
    enterprise_id = tenant.enterprise_id
    user_id = f"user_{uuid4().hex[:8]}"
    await seed_users(session, [user_id], enterprise_id=enterprise_id)

    # 4 active (current_turn > 0) + 2 empty (current_turn == 0) = 6 rows.
    for i in range(6):
        case = Case(
            case_id=f"case_{uuid4().hex[:12]}",
            user_id=user_id,
            enterprise_id=enterprise_id,
            title=f"PG paginate {i}",
            state=CaseState.INQUIRY,
            inquiry=InquiryData(),
        )
        object.__setattr__(case, "current_turn", 0 if i >= 4 else i + 1)
        await pg_repo.save(case)

    # Pagination: distinct, non-overlapping pages; total is the true count,
    # independent of the page size.
    page1, total1 = await pg_repo.list(user_id=user_id, limit=2, offset=0)
    page2, total2 = await pg_repo.list(user_id=user_id, limit=2, offset=2)
    assert total1 == 6 and total2 == 6
    assert len(page1) == 2 and len(page2) == 2
    assert {c.case_id for c in page1}.isdisjoint({c.case_id for c in page2})

    # offset past the end: empty page, but the true total is still reported.
    beyond, total_beyond = await pg_repo.list(user_id=user_id, limit=2, offset=6)
    assert beyond == []
    assert total_beyond == 6

    # include_empty pushed into SQL: total drops to 4 (COUNT excludes empties)
    # and every returned row is non-empty. Walk all pages; total stays constant.
    _, total_active = await pg_repo.list(user_id=user_id, include_empty=False)
    assert total_active == 4
    seen, offset = [], 0
    while offset < total_active:
        page, total = await pg_repo.list(
            user_id=user_id, include_empty=False, limit=3, offset=offset
        )
        assert total == 4  # COUNT matches the filtered SELECT on every page
        seen.extend(page)
        offset += 3
    assert len(seen) == 4
    assert all(c.current_turn > 0 for c in seen)


@pytest.mark.asyncio
async def test_message_authorship_round_trips_on_both_read_paths(pg_repo, tenant):
    """Per-turn authorship survives PostgreSQL (ADR-013 D4; ADR-011 D5).

    PostgreSQL reads messages two different ways — `get_messages()` runs a plain
    SELECT, while `get()` aggregates them with `json_agg(jsonb_build_object(...))`
    inside the big case query. Both dropped `author_id`, and neither is exercised
    by the SQLite suite, so both are asserted here.
    """
    session = pg_repo.db
    enterprise_id = tenant.enterprise_id
    owner_id = f"user_{uuid4().hex[:8]}"
    teammate_id = f"user_{uuid4().hex[:8]}"
    await seed_users(session, [owner_id, teammate_id], enterprise_id=enterprise_id)
    case = _make_case(enterprise_id, owner_id)
    await pg_repo.save(case)

    # The three author states a transcript can hold: the owner, a second account
    # (a former owner after ``fm-reassign-cases``, or a teammate the case was
    # handed to — only the driver writes turns, ADR-020 D2), and
    # an unauthored assistant turn.
    for idx, (role, content, author_id) in enumerate(
        [
            ("user", "owner asks", owner_id),
            ("user", "teammate adds context", teammate_id),
            ("assistant", "here is the analysis", None),
        ]
    ):
        assert await pg_repo.add_message(
            case.case_id,
            {
                "message_id": f"msg_{uuid4().hex[:12]}",
                "turn_number": idx,
                "role": role,
                "content": content,
                "created_at": datetime.now(timezone.utc),
                "author_id": author_id,
            },
        )

    expected = {
        "owner asks": owner_id,
        "teammate adds context": teammate_id,
        "here is the analysis": None,
    }

    via_get_messages = await pg_repo.get_messages(case.case_id)
    assert {m["content"]: m["author_id"] for m in via_get_messages} == expected

    reloaded = await pg_repo.get(case.case_id)
    assert {m.get("content"): m.get("author_id") for m in reloaded.messages} == expected


@pytest.mark.asyncio
async def test_message_authorship_is_write_once_but_fillable(pg_repo, tenant):
    """The upsert's COALESCE, asserted on PostgreSQL.

    `save()` routes messages through `_upsert_messages` on both backends, and
    both omit-vs-COALESCE decisions are made in separate SQL. The SQLite suite
    cannot speak for this one.
    """
    session = pg_repo.db
    enterprise_id = tenant.enterprise_id
    owner_id = f"user_{uuid4().hex[:8]}"
    teammate_id = f"user_{uuid4().hex[:8]}"
    await seed_users(session, [owner_id, teammate_id], enterprise_id=enterprise_id)
    case = _make_case(enterprise_id, owner_id)
    await pg_repo.save(case)

    attributed = f"msg_{uuid4().hex[:12]}"
    unattributed = f"msg_{uuid4().hex[:12]}"
    await pg_repo.add_message(
        case.case_id,
        {
            "message_id": attributed,
            "turn_number": 1,
            "role": "user",
            "content": "already attributed",
            "created_at": datetime.now(timezone.utc),
            "author_id": teammate_id,
        },
    )
    await pg_repo.add_message(
        case.case_id,
        {
            "message_id": unattributed,
            "turn_number": 2,
            "role": "user",
            "content": "not yet attributed",
            "created_at": datetime.now(timezone.utc),
        },
    )

    # A re-save that strips one author and supplies the other: the captured one
    # must survive, the absent one must be filled.
    reloaded = await pg_repo.get(case.case_id)
    for msg in reloaded.messages:
        if msg.get("message_id") == attributed:
            msg.pop("author_id", None)
        elif msg.get("message_id") == unattributed:
            msg["author_id"] = owner_id
    await pg_repo.save(reloaded)

    by_content = {
        m["content"]: m["author_id"] for m in await pg_repo.get_messages(case.case_id)
    }
    assert by_content["already attributed"] == teammate_id  # not erased
    assert by_content["not yet attributed"] == owner_id  # filled


@pytest.mark.asyncio
async def test_an_id_less_row_is_completed_not_skipped(pg_repo, tenant, pg_engine):
    """#1418 on the PRODUCTION backend, not only on SQLite.

    ``_upsert_messages`` used to ``continue`` past any row without a
    ``message_id``, so the aggregate save reported success and the transcript
    line was gone. The same two lines existed in both backends; a guard
    covering only SQLite would leave the cloud one unpinned.

    Also pins the two properties the mint is FOR: the id is written back, so a
    second save conflicts onto the row instead of inserting a duplicate, and
    the line keeps its place. Ordering is a real temporal comparison here
    (``timestamptz``), not SQLite's text sort, so this half needs its own test.
    """
    session = pg_repo.db
    enterprise_id = tenant.enterprise_id
    user_id = f"user_{uuid4().hex[:8]}"
    await seed_users(session, [user_id], enterprise_id=enterprise_id)
    case = _make_case(enterprise_id, user_id)

    case.messages.append(
        {
            "message_id": f"msg_{uuid4().hex[:12]}",
            "role": "user",
            "content": "1. live-path row",
            "turn_number": 1,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    # No message_id — complete in every other respect, so the only thing the
    # repository supplies is the one field it may invent.
    case.messages.append(
        {
            "role": "assistant",
            "content": "2. id-less row",
            "turn_number": 1,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    await pg_repo.save(case)

    minted = case.messages[1]["message_id"]
    assert minted, "the mint must be written back to the caller's dict"

    await pg_repo.save(case)  # must conflict onto the row, not duplicate it

    # Read back through a SEPARATE session: the writing session sees its own
    # uncommitted state. ``pg_engine`` is the AsyncEngine the fixture was built
    # from; ``session.get_bind()`` hands back the SYNC engine underneath it.
    other_session_factory = async_sessionmaker(pg_engine, expire_on_commit=False)
    async with other_session_factory() as other:
        messages = await PostgreSQLHybridCaseRepository(other).get_messages(
            case.case_id
        )
        rows = await other.execute(
            text("SELECT message_id FROM case_messages WHERE case_id = :c"),
            {"c": case.case_id},
        )
        ids = [r[0] for r in rows.fetchall()]

    assert [m.get("content") for m in messages] == [
        "1. live-path row",
        "2. id-less row",
    ]
    assert sorted(ids) == sorted([case.messages[0]["message_id"], minted])


@pytest.mark.asyncio
async def test_the_save_refuses_what_it_cannot_know(pg_repo, tenant):
    """The other half of #1418's rule, on PostgreSQL: stamp only what you
    witnessed.

    ``save(case)`` replays a list assembled at moments the repository never
    saw, so it refuses a row whose creation time or turn it was not told rather
    than inventing one — a guessed ``created_at`` was measured placing a row
    appended FIRST after a row appended SECOND, and ``turn_number`` used to be
    the row's index in the list, which anchors then key on.
    """
    session = pg_repo.db
    enterprise_id = tenant.enterprise_id
    user_id = f"user_{uuid4().hex[:8]}"
    await seed_users(session, [user_id], enterprise_id=enterprise_id)

    base = _make_case(enterprise_id, user_id)
    base.messages.append({"role": "user", "content": "no created_at", "turn_number": 1})
    with pytest.raises(Exception, match="cannot know when a message was created"):
        await pg_repo.save(base)

    other = _make_case(enterprise_id, user_id)
    other.messages.append(
        {
            "role": "user",
            "content": "no turn",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    with pytest.raises(Exception, match="does not know which turn"):
        await pg_repo.save(other)


@pytest.mark.asyncio
async def test_the_save_refuses_a_case_it_could_not_load(pg_repo, tenant):
    """#1795: the SQLite save re-validates the whole aggregate before writing,
    and this one did not, so a case holding an invalid nested model was stored
    and then refused by every load. Refused before any write now."""
    session = pg_repo.db
    enterprise_id = tenant.enterprise_id
    user_id = f"user_{uuid4().hex[:8]}"
    await seed_users(session, [user_id], enterprise_id=enterprise_id)

    case = _make_case(enterprise_id, user_id)
    # Confirmed and then emptied: ``InquiryData`` refuses that, and has no
    # ``validate_assignment`` to refuse it at the assignment.
    case.inquiry.proposed_problem_statement = ""
    with pytest.raises(Exception, match="proposed_problem_statement"):
        await pg_repo.save(case)

    stored = await session.execute(
        text("SELECT count(*) FROM cases WHERE case_id = :c"), {"c": case.case_id}
    )
    assert stored.scalar() == 0


@pytest.mark.asyncio
async def test_search_state_is_a_where_clause_not_a_post_filter(pg_repo, tenant):
    """``search(state=...)`` narrows in SQL, ahead of the LIMIT (#1416).

    ``CaseSearchRequest.state`` was declared and published for as long as the
    endpoint existed and ``ICaseRepository.search`` had no parameter for it to
    reach, so ``POST /cases/search`` answered 200 with every state — the
    declared-accepted-never-applied shape of faultmaven-dashboard#51 and #1413.

    Placement is the half that needs a real database. ``search`` limits in SQL
    and orders by ``ts_rank DESC, updated_at DESC``, so a state applied after
    the query is a state applied to an already-shortened list. The corpus below
    puts both INQUIRY rows at the top of that ordering: a ``LIMIT 2`` asking for
    INVESTIGATING therefore comes back EMPTY unless the predicate is in the
    WHERE clause.
    """
    session = pg_repo.db
    enterprise_id = tenant.enterprise_id
    user_id = f"user_{uuid4().hex[:8]}"
    await seed_users(session, [user_id], enterprise_id=enterprise_id)

    # Four cases, identically shaped titles so ts_rank ties and ``updated_at``
    # decides the order. States alternate two and two.
    seeds = []
    for word, state in (
        ("alpha", CaseState.INQUIRY),
        ("beta", CaseState.INQUIRY),
        ("gamma", CaseState.INVESTIGATING),
        ("delta", CaseState.INVESTIGATING),
    ):
        case = _make_case(enterprise_id, user_id)
        object.__setattr__(case, "title", f"{word} widget")
        object.__setattr__(case, "state", state)
        await pg_repo.save(case)
        seeds.append((case, state))

    # Stamp the ordering explicitly: ``save`` writes ``updated_at = now()``, and
    # which rows a LIMIT takes is the whole point of the assertion below.
    # ``created_at`` moves with it — Case refuses a row created after its last
    # update.
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for offset, (case, _) in enumerate(seeds):
        await session.execute(
            text(
                "UPDATE cases SET updated_at = :ts, created_at = :ts "
                "WHERE case_id = :cid"
            ),
            {"ts": base.replace(day=28 - offset), "cid": case.case_id},
        )
    await session.commit()

    inquiry_ids = {c.case_id for c, s in seeds if s is CaseState.INQUIRY}
    investigating_ids = {c.case_id for c, s in seeds if s is CaseState.INVESTIGATING}

    # It narrows at all.
    everything, _ = await pg_repo.search(query="widget", user_id=user_id)
    assert {c.case_id for c in everything} == inquiry_ids | investigating_ids

    narrowed, _ = await pg_repo.search(
        query="widget", user_id=user_id, state=CaseState.INVESTIGATING
    )
    assert {c.case_id for c in narrowed} == investigating_ids

    # The arrangement the next assertion depends on, CAPTURED rather than
    # assumed: the two rows a LIMIT 2 takes are both INQUIRY.
    top_two, _ = await pg_repo.search(query="widget", user_id=user_id, limit=2)
    assert {c.case_id for c in top_two} == inquiry_ids

    # …and so the predicate has to be upstream of the LIMIT to find anything.
    under_limit, _ = await pg_repo.search(
        query="widget", user_id=user_id, state=CaseState.INVESTIGATING, limit=2
    )
    assert {c.case_id for c in under_limit} == investigating_ids

    # The second return value is a TOTAL, not the page length. This repository
    # returned `len(cases)` until this change, which is indistinguishable from a
    # true count on any corpus smaller than the limit — so the assertion is made
    # under a limit the corpus exceeds. Nothing reads the value today, which is
    # how it stayed wrong.
    page, total = await pg_repo.search(query="widget", user_id=user_id, limit=2)
    assert len(page) == 2
    assert total == 4

    narrowed_page, narrowed_total = await pg_repo.search(
        query="widget", user_id=user_id, state=CaseState.INVESTIGATING
    )
    assert len(narrowed_page) == 2
    assert narrowed_total == 2


@pytest.mark.asyncio
async def test_message_readers_order_by_time_then_turn(pg_repo, tenant, pg_engine):
    """The #1428 divergence, on the backend where it was measured.

    PostgreSQL reads messages two ways — ``get()`` aggregates them inside the
    big case query, ``get_messages()`` runs a plain SELECT — and they carried
    DIFFERENT order-bys: the aggregate had a ``turn_number`` tiebreaker and the
    plain one did not. Two rows sharing a ``created_at`` therefore came back in
    OPPOSITE orders depending on which reader a caller used.

    Ordering here is a real temporal comparison (``timestamptz``), not
    SQLite's text sort, so this half needs its own test.

    Rows equal on both keys are unordered: PostgreSQL returns a tie in
    whatever order its plan produces, so the same-turn pair is asserted as a
    set. No writer produces a tie (``CaseRepository.message_sort_key``).
    """
    session = pg_repo.db
    enterprise_id = tenant.enterprise_id
    user_id = f"user_{uuid4().hex[:8]}"
    await seed_users(session, [user_id], enterprise_id=enterprise_id)
    case = _make_case(enterprise_id, user_id)

    same = "2026-06-13T10:15:30.123456+00:00"
    # Appended OUT of turn order, so a reader missing the ``turn_number`` key
    # (all three then tie) can return turn 2 ahead of turn 1. A tiebreaker past
    # the pair is the architecture test's to refuse
    # (``test_message_read_order_is_uniform.py``).
    for mid, turn, content in [
        ("msg_bbb", 2, "2. turn 2 appended first"),
        ("msg_zzz", 1, "1. turn 1"),
        ("msg_aaa", 2, "3. turn 2 appended second"),
    ]:
        case.messages.append(
            {
                "message_id": mid,
                "role": "user",
                "content": content,
                "turn_number": turn,
                "created_at": same,
            }
        )
    await pg_repo.save(case)

    other_session_factory = async_sessionmaker(pg_engine, expire_on_commit=False)
    async with other_session_factory() as other:
        repo = PostgreSQLHybridCaseRepository(other)
        via_get = [m.get("content") for m in (await repo.get(case.case_id)).messages]
        via_get_messages = [
            m.get("content") for m in await repo.get_messages(case.case_id)
        ]

    # Turn decides between rows sharing a timestamp; the turn-2 pair is a tie.
    for name, got in (("get()", via_get), ("get_messages()", via_get_messages)):
        assert got[0] == "1. turn 1", f"{name}: turn did not decide: {got}"
        assert sorted(got[1:]) == [
            "2. turn 2 appended first",
            "3. turn 2 appended second",
        ], f"{name}: {got}"


@pytest.mark.asyncio
async def test_time_still_dominates_the_turn_number_on_postgres(
    pg_repo, tenant, pg_engine
):
    """Positive control on the production backend.

    Without it, ordering by ``turn_number`` first would satisfy the
    equal-timestamp test above while reordering every real transcript. The
    SQLite class pins this too, but ``timestamptz`` compares differently from
    text and the two clauses are written separately.
    """
    session = pg_repo.db
    enterprise_id = tenant.enterprise_id
    user_id = f"user_{uuid4().hex[:8]}"
    await seed_users(session, [user_id], enterprise_id=enterprise_id)
    case = _make_case(enterprise_id, user_id)

    case.messages.append(
        {
            "message_id": "msg_early",
            "role": "user",
            "content": "earlier in time, higher turn",
            "turn_number": 9,
            "created_at": "2026-06-13T10:00:00+00:00",
        }
    )
    case.messages.append(
        {
            "message_id": "msg_late",
            "role": "user",
            "content": "later in time, lower turn",
            "turn_number": 1,
            "created_at": "2026-06-13T11:00:00+00:00",
        }
    )
    await pg_repo.save(case)

    other_session_factory = async_sessionmaker(pg_engine, expire_on_commit=False)
    async with other_session_factory() as other:
        got = [
            m.get("content")
            for m in await PostgreSQLHybridCaseRepository(other).get_messages(
                case.case_id
            )
        ]

    assert got == ["earlier in time, higher turn", "later in time, lower turn"]


@pytest.mark.asyncio
async def test_every_case_field_round_trips_on_postgres(tenant):
    """The SQLite guard (``case_roundtrip_guard``, #2945) on real PostgreSQL:
    each ``Case`` field survives ``save`` and a ``get`` on a fresh session."""
    driver_id, organization_id = f"user_{uuid4().hex[:8]}", f"org_{uuid4().hex[:8]}"
    async with tenant.factory() as session:
        await seed_users(session, [driver_id], enterprise_id=tenant.enterprise_id)
        await session.execute(
            text(
                "INSERT INTO organizations (organization_id, enterprise_id, name, slug)"
                " VALUES (:oid, :eid, 'O', :oid)"
            ),
            {"oid": organization_id, "eid": tenant.enterprise_id},
        )
        await session.commit()

    async def save(case):
        async with tenant.factory() as session:
            return await PostgreSQLHybridCaseRepository(session).save(case)

    async def get_fresh(case_id):
        async with tenant.factory() as session:
            return await PostgreSQLHybridCaseRepository(session).get(case_id)

    fixtures = roundtrip_fixtures(
        tenant.enterprise_id, organization_id, tenant.owner, driver_id
    )
    await assert_every_field_round_trips(save, get_fresh, fixtures)


async def test_a_column_added_to_cases_fails_no_read_on_a_running_server():
    """The migration of a rolling update, beside a server that already serves
    (#3576): ``get`` is prepared on a pooled connection, and its result keeps its
    shape. In a database of its own, because the column stays."""
    async with database_of_its_own(os.environ["DATABASE_URL"], "fm_added") as url:
        result = alembic_on(url, "upgrade head")
        assert result.returncode == 0, result.stderr[-2000:]
        async with pg_tenant(url, "added") as tenant:
            engine = create_async_engine(url, pool_size=1, max_overflow=0)
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            case = _make_case(tenant.enterprise_id, tenant.owner)

            async def read() -> tuple[int, Case]:
                async with sessions() as session:
                    backend = await session.scalar(text("SELECT pg_backend_pid()"))
                    repository = PostgreSQLHybridCaseRepository(session)
                    return backend, await repository.get(case.case_id)

            try:
                async with sessions() as session:
                    await PostgreSQLHybridCaseRepository(session).save(case)
                before = [await read() for _ in range(3)]
                await _execute(url, "ALTER TABLE cases ADD COLUMN added_later TEXT")
                after = await read()
            finally:
                await engine.dispose()
            assert before == [after] * 3
            assert after[1].title == case.title
