"""027_deletion_mark

The mark a delete puts on a row before it erases anything (#3566, ADR-022):
``cases.deleting_since`` and ``knowledge_items.deleting_since``, and the
append-only ``deletion_records``, which has no foreign key so it outlives what
it names. Nothing sets the mark yet, and with nothing marked nothing changes.

**The database refuses writes to a marked row**, by ``BEFORE`` triggers, so an
older pod or a lost Redis key changes nothing:

- on ``cases`` and ``knowledge_items``, an UPDATE that names any column but the
  ``ON DELETE SET NULL`` keys, and one that sets such a key to a value. An
  UPDATE that only nulls the key passes: that is how the database deletes the
  user, organization or file it names;
- on the tables that hold a case's rows, an INSERT, and an UPDATE by the same
  rule, when the case the row is in, or is moved to, is marked;
- an INSERT into ``conversion_jobs`` for a marked case, and a
  ``conversion_drafts`` link to a marked item.

DELETE is never refused. An UPDATE trigger is ``UPDATE OF <columns>``, so a
revision that adds a column to one of these tables must create its trigger
again (``tests/integration/test_deletion_mark_triggers.py`` fails until it
does), and one that updates their rows disables the triggers within itself
(``docs/guides/database-migrations.md``).

**Refusal.** PostgreSQL raises SQLSTATE 23514 naming the constraint
``case_being_deleted`` or ``knowledge_item_being_deleted``; SQLite, which sends
no constraint name, aborts with that name as the whole message.

**PostgreSQL.** The trigger functions run as the writing role, with the path
revision 005 settled on and qualified relations. The parent lookup is under row
security: a role that may write a child row is bound to its enterprise, which is
its case's, or is exempt. ``deletion_records`` gets the plain tenant policy. The
operator case list's two functions leave marked cases out; each is redefined
from its stored definition, which keeps its owner, grants, settings and comment.

``downgrade()`` drops all of it, the marks and the records included.

Revision ID: 13ef220cadf4
Revises: 4492ab088c62
Create Date: 2026-12-27 12:00:00
"""

from typing import Iterator, NamedTuple, Optional, Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "13ef220cadf4"  # pragma: allowlist secret
down_revision: Union[str, Sequence[str], None] = (
    "4492ab088c62"  # pragma: allowlist secret
)
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

RECORDS = "deletion_records"
MARKED = ("cases", "knowledge_items")
CASE_REFUSAL = "case_being_deleted"
ITEM_REFUSAL = "knowledge_item_being_deleted"

#: Every column of every guarded table; ``?`` marks an ``ON DELETE SET NULL`` key.
_GUARDED = """
cases: organization_id? driver_id? case_id enterprise_id user_id title description
    state source investigation_strategy current_turn turns_without_progress version
    closure_reason last_activity_at resolved_at closed_at disposition_eligibility
    inquiry problem_verification working_conclusion root_cause_conclusion
    escalation_state documentation progress metadata created_at updated_at
    deleting_since
knowledge_items: organization_id? owner_id? verified_by? item_id enterprise_id scope
    title content item_type category tags embedding_model embedding_vector
    embedding_version source_url author language verification_level
    verification_reason verified_at view_count helpful_count not_helpful_count
    last_retrieved_at is_published ingest_complete vector_generation metadata
    created_at updated_at deleting_since
case_actions: organization_id? transition_id enterprise_id case_id from_state to_state
    reason triggered_by metadata transitioned_at
case_entities: organization_id? case_id enterprise_id entity_type entity_value
    evidence_id mention_count in_error_context first_seen_ts
case_messages: organization_id? message_id enterprise_id case_id turn_number role
    content author_id token_count metadata created_at
case_tags: organization_id? tag_id enterprise_id case_id tag created_at
causal_edges: organization_id? edge_id enterprise_id case_id cause_node_id
    effect_node_id and_group reasoning created_at_turn created_at
causal_nodes: organization_id? node_id enterprise_id case_id statement node_type
    node_state validation_method belief signature_consistent actionable category
    state_epoch generated_at_turn last_updated_turn last_progress_at_turn
    iterations_without_progress refutation_reason rationale metadata proposed_at
    updated_at
evidence: organization_id? source_file_id? evidence_id enterprise_id case_id category
    source_type primary_purpose analysis processing_mode advances_milestones summary
    extract is_primary reliability_score tags collected_at_turn coverage_start_ts
    coverage_end_ts coverage_source vectorized collected_by metadata created_at
    updated_at
evidence_needs: organization_id? need_id enterprise_id case_id purpose request_text
    rationale priority state obtainability motivating_hypothesis_ids surfaced_turns
    engine_inferred superseded_reason created_at_turn created_at updated_at
hypotheses: organization_id? root_node_id? created_by? updated_by? hypothesis_id
    enterprise_id case_id path statement state likelihood initial_likelihood category
    generation_mode rationale retirement_reason refutation_reason generated_at_turn
    last_updated_turn last_progress_at_turn iterations_without_progress tested_at
    concluded_at metadata proposed_at updated_at
llm_turn_spend: enterprise_id case_id turn_number investigation_turn actor_user_id
    billing_subject_kind billing_subject_id input_tokens output_tokens
    cache_read_tokens cache_write_tokens spend_weighted_tokens calls
    low_confidence_calls unpriced_calls estimated_cost_usd occurred_at
reports: organization_id? generated_by? report_id enterprise_id case_id report_type
    version is_current linked_to_closure title content format generation_status
    generation_time_ms metadata generated_at updated_at
solutions: organization_id? hypothesis_id? node_id? verification_evidence_id?
    solution_id enterprise_id case_id quadrant title description solution_type state
    risk_level estimated_effort immediate_action longterm_fix implementation_steps
    commands risks proposed_by applied_by verification_method effectiveness
    verification_result verified_at metadata proposed_at applied_at updated_at
turn_receipts: enterprise_id case_id author_id idempotency_key request_fingerprint
    turn_number response created_at
uploaded_files: organization_id? uploaded_by? file_id enterprise_id case_id filename
    size_bytes content_type content_hash storage_ref upload_source uploaded_at_turn
    metadata summary structural_index data_type coverage_start_ts coverage_end_ts
    coverage_source uploaded_at
causal_node_evidence: organization_id? node_id evidence_id enterprise_id stance
    stance_confidence reasoning linked_at_turn created_at
evidence_need_fulfillment: organization_id? need_id evidence_id enterprise_id
    linked_at_turn created_at
hypothesis_evidence: organization_id? linked_by? hypothesis_id evidence_id
    enterprise_id relationship_type confidence linked_at_turn created_at
"""

_OF_CASE = "{s}cases AS d WHERE d.case_id IN ({case_id})"
_VIA = "{{s}}{0} AS p JOIN {{s}}cases AS d ON d.case_id = p.case_id WHERE p.{1} IN ({{{1}}})"

#: The marked parent of a row, by primary key: each function's refusal, and the
#: rows it looks among. ``{column}`` is the row's own value of that column.
_LOOKUPS = {
    "refuse_marked_case_row": (CASE_REFUSAL, _OF_CASE),
    "refuse_marked_case_node": (CASE_REFUSAL, _VIA.format("causal_nodes", "node_id")),
    "refuse_marked_case_need": (CASE_REFUSAL, _VIA.format("evidence_needs", "need_id")),
    "refuse_marked_case_hypothesis": (
        CASE_REFUSAL,
        _VIA.format("hypotheses", "hypothesis_id"),
    ),
    "refuse_marked_item_link": (
        ITEM_REFUSAL,
        "{s}knowledge_items AS d WHERE d.item_id IN ({knowledge_item_id})",
    ),
    # No lookup: the trigger's own condition has decided.
    "refuse_marked_case": (CASE_REFUSAL, None),
    "refuse_marked_item": (ITEM_REFUSAL, None),
    "refuse_record_update": ("deletion_records_append_only", None),
}
_FUNCTION_OF = {
    "cases": "refuse_marked_case",
    "knowledge_items": "refuse_marked_item",
    "causal_node_evidence": "refuse_marked_case_node",
    "evidence_need_fulfillment": "refuse_marked_case_need",
    "hypothesis_evidence": "refuse_marked_case_hypothesis",
}


class _Trigger(NamedTuple):
    table: str
    suffix: str
    event: str
    function: str
    when: Optional[str] = None

    @property
    def name(self) -> str:
        return f"deleting_{self.table}_{self.suffix}"


def _triggers() -> Iterator[_Trigger]:
    for entry in _GUARDED.strip().replace("\n    ", " ").splitlines():
        table, _, listed = entry.partition(": ")
        keys = [c[:-1] for c in listed.split() if c.endswith("?")]
        others = ", ".join(c for c in listed.split() if not c.endswith("?"))
        function = _FUNCTION_OF.get(table, "refuse_marked_case_row")
        marked = "OLD.deleting_since IS NOT NULL" if table in MARKED else None
        if not marked:
            yield _Trigger(table, "insert", "INSERT", function)
        yield _Trigger(table, "update", f"UPDATE OF {others}", function, marked)
        # One trigger per key: nulling one key must pass whatever another holds.
        for key in keys:
            sets = " AND ".join(filter(None, (marked, f"NEW.{key} IS NOT NULL")))
            yield _Trigger(table, key, f"UPDATE OF {key}", function, sets)
    yield _Trigger("conversion_jobs", "insert", "INSERT", "refuse_marked_case_row")
    for event in ("INSERT", "UPDATE OF knowledge_item_id"):
        yield _Trigger(
            "conversion_drafts",
            event.split()[0].lower(),
            event,
            "refuse_marked_item_link",
            "NEW.knowledge_item_id IS NOT NULL",
        )
    yield _Trigger(RECORDS, "update", "UPDATE", "refuse_record_update")


def _marked_parent(function: str, schema: str, rows: Sequence[str]) -> Optional[str]:
    """The ``EXISTS`` over the function's lookup, for the values ``rows`` hold."""
    lookup = _LOOKUPS[function][1]
    if lookup is None:
        return None
    columns = ("case_id", "node_id", "need_id", "hypothesis_id", "knowledge_item_id")
    values = {c: ", ".join(f"{row}.{c}" for row in rows) for c in columns}
    found = lookup.format(s=schema, **values)
    return f"EXISTS (SELECT 1 FROM {found} AND d.deleting_since IS NOT NULL)"


def _create_triggers(is_pg: bool) -> None:
    if is_pg:
        for function, (refusal, _) in _LOOKUPS.items():
            # On INSERT, OLD is a row of NULLs, which matches nothing.
            marked = _marked_parent(function, "public.", ("NEW", "OLD")) or "true"
            op.execute(f"""
                CREATE FUNCTION public.{function}() RETURNS trigger
                LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
                BEGIN
                    IF {marked} THEN
                        RAISE EXCEPTION '{refusal}'
                            USING ERRCODE = '23514', CONSTRAINT = '{refusal}';
                    END IF;
                    RETURN NEW;
                END;
                $$
                """)
    for t in _triggers():
        rows = ("NEW",) if t.event == "INSERT" else ("NEW", "OLD")
        conditions = [t.when, None if is_pg else _marked_parent(t.function, "", rows)]
        when = " AND ".join(filter(None, conditions))
        action = (
            f"EXECUTE FUNCTION public.{t.function}()"
            if is_pg
            else f"BEGIN SELECT RAISE(ABORT, '{_LOOKUPS[t.function][0]}'); END"
        )
        op.execute(
            f"CREATE TRIGGER {t.name} BEFORE {t.event} ON {t.table} FOR EACH ROW "
            f"{f'WHEN ({when}) ' if when else ''}{action}"
        )


_LISTED = "WHERE (p_state IS NULL"
_LISTED_UNMARKED = "WHERE k.deleting_since IS NULL AND (p_state IS NULL"


def _redefine_operator_list(old: str, new: str) -> None:
    op.execute(f"""
        DO $do$
        DECLARE f record;
        BEGIN
            FOR f IN SELECT p.proname, pg_catalog.pg_get_functiondef(p.oid) AS body
                       FROM pg_catalog.pg_proc p
                      WHERE p.pronamespace = 'public'::regnamespace
                        AND p.proname IN ('admin_case_metadata_page',
                                          'admin_case_metadata_count')
            LOOP
                IF strpos(f.body, '{old}') = 0 THEN
                    RAISE EXCEPTION 'unexpected body of %', f.proname;
                END IF;
                EXECUTE replace(f.body, '{old}', '{new}');
            END LOOP;
        END
        $do$
        """)


def upgrade() -> None:
    """Add the mark, the records and the triggers."""
    is_pg = op.get_context().dialect.name == "postgresql"
    for table in MARKED:
        op.add_column(
            table,
            sa.Column("deleting_since", sa.DateTime(timezone=True), nullable=True),
        )
    op.create_table(
        RECORDS,
        sa.Column("record_id", sa.String(length=36), nullable=False),
        sa.Column("subject_kind", sa.String(length=20), nullable=False),
        sa.Column("subject_id", sa.String(length=36), nullable=False),
        sa.Column("enterprise_id", sa.String(length=36), nullable=False),
        sa.Column("attempt_id", sa.String(length=36), nullable=False),
        sa.Column("state", sa.String(length=20), nullable=False),
        sa.Column("ids", postgresql.JSONB() if is_pg else sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("record_id"),
        sa.UniqueConstraint(
            "subject_kind",
            "subject_id",
            "attempt_id",
            "state",
            name="deletion_records_once_per_state",
        ),
    )
    op.create_index("ix_deletion_records_enterprise", RECORDS, ["enterprise_id"])
    _create_triggers(is_pg)
    if is_pg:
        op.execute(f"ALTER TABLE {RECORDS} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {RECORDS}_tenant_isolation ON {RECORDS} USING "
            "(enterprise_id = current_setting('app.current_enterprise_id', true))"
        )
        _redefine_operator_list(_LISTED, _LISTED_UNMARKED)


def downgrade() -> None:
    """Drop the triggers first: they name what the rest drops."""
    if op.get_context().dialect.name == "postgresql":
        _redefine_operator_list(_LISTED_UNMARKED, _LISTED)
        for function in _LOOKUPS:
            op.execute(f"DROP FUNCTION public.{function}() CASCADE")
    else:
        for trigger in _triggers():
            op.execute(f"DROP TRIGGER {trigger.name}")
    op.drop_table(RECORDS)
    for table in MARKED:
        op.drop_column(table, "deleting_since")
