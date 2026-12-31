"""031_trimmed_case

What the database refuses for a trimmed case (#3576): one with a row in
``case_archives`` whose ``trimmed_at`` is set. Its content is then only in its
archive. Nothing sets ``trimmed_at`` yet, so today this refuses nothing.

- **No new row**: an INSERT into each table whose ``case_id`` goes with the case,
  ``case_archives`` included.
- **No new content**: an UPDATE of ``cases`` that names a column the archive
  holds, or ``archived_at`` or ``archive_undone_at``. The other columns stay
  writable: a driver is released, a case is reassigned, marked as being deleted.

DELETE is never refused. The transaction that trims passes, because it sets
``trimmed_at`` last. These tables have no trigger:

- ``causal_node_evidence``, ``evidence_need_fulfillment``, ``hypothesis_evidence``:
  a link needs its parent rows, and the trim deletes them;
- ``conversion_jobs``: a conversion outlives its case and is not in the archive;
- ``resource_shares``: a trimmed case keeps its shares, and one can be removed;
- ``operator_access_audit``, ``operator_access_grants``, ``user_audit_log``: a
  trimmed case can still be read about, reassigned and deleted, which they record;
- ``deletion_records``: it can still be deleted.

**The order of the insert's two statements** is what makes it hold on PostgreSQL.
The function takes the case's row ``FOR KEY SHARE`` first, the lock the foreign
key's check takes later anyway, so it waits for a transaction that trims. Only
then, in a statement of its own, which at ``READ COMMITTED`` sees what committed
meanwhile, does it ask whether the case is trimmed. In one statement, or without
the lock, the insert would ask first and wait later. An UPDATE of ``cases`` has the
row's lock before its trigger runs. On SQLite one transaction writes at a time.

**The transaction that trims** uses no savepoint at all. Its ``SELECT ... FOR
UPDATE`` of the case's row is its first statement that touches that row or inserts
a row that names the case. Then it updates the row. Otherwise PostgreSQL can take
an insert at ``REPEATABLE READ`` or above whose transaction began before the trim.

**Refusal.** As revision 027's, under the name ``case_trimmed``. The functions run
as the writing role, by 027's settings. A role that inserts such a row needs
UPDATE on ``cases`` for the lock, which the runtime role has. A case that is being
deleted too is refused as 027 refuses it.

``case_archives`` gains ``cleared_at``, when the other stores were last cleared of
the case, and ``checked_at``, when the archive was last checked; both NULL. Its
update trigger from 030 names its columns, so it is created again with these.

``downgrade()`` drops the triggers, the functions and the two columns, and puts
back 030's trigger.

Revision ID: d63c5593fee4
Revises: b2c832d96f73
Create Date: 2026-12-31 18:00:00
"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "d63c5593fee4"  # pragma: allowlist secret
down_revision: Union[str, None] = "b2c832d96f73"  # pragma: allowlist secret
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ARCHIVES = "case_archives"
COLUMNS = ("cleared_at", "checked_at")
_ARCHIVES_AT_030 = (
    "archive_id enterprise_id case_id manifest_hash written_at trimmed_at".split()
)

#: The tables a trimmed case gets no new row in, in the order 027 locks them.
_ROWS = """
    case_actions case_archives case_entities case_messages case_tags causal_edges
    causal_nodes evidence evidence_needs hypotheses llm_turn_spend reports solutions
    turn_receipts uploaded_files
""".split()

#: The columns of ``cases`` that an archive holds, then the two marks.
_CONTENT = """
    case_id title description state source closure_reason investigation_strategy
    current_turn turns_without_progress inquiry problem_verification
    working_conclusion root_cause_conclusion escalation_state documentation progress
    metadata disposition_eligibility resolved_at closed_at created_at
    archived_at archive_undone_at
""".split()

_TRIMMED = (
    "EXISTS (SELECT 1 FROM {schema}case_archives AS a "
    "WHERE a.case_id = {row}.case_id AND a.trimmed_at IS NOT NULL)"
)
#: Each function: the row whose case it asks about, and what it does first.
_FUNCTIONS = {
    "refuse_trimmed_case_row": (
        "NEW",
        "PERFORM 1 FROM public.cases AS c WHERE c.case_id = NEW.case_id "
        "FOR KEY SHARE;",
    ),
    "refuse_trimmed_case_content": ("OLD", ""),
}


def _is_pg() -> bool:
    return op.get_context().dialect.name == "postgresql"


def _create_functions() -> None:
    for function, (row, first) in _FUNCTIONS.items():
        op.execute(f"""
            CREATE FUNCTION public.{function}() RETURNS trigger
            LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
            BEGIN
                {first}
                IF {_TRIMMED.format(schema="public.", row=row)} THEN
                    RAISE EXCEPTION 'case_trimmed'
                        USING ERRCODE = '23514', CONSTRAINT = 'case_trimmed';
                END IF;
                RETURN NEW;
            END;
            $$
            """)


def _create_trigger(name: str, event: str, table: str, function: str) -> None:
    """On PostgreSQL the function looks the case up; on SQLite the trigger does."""
    if _is_pg():
        action = f"EXECUTE FUNCTION public.{function}()"
    else:
        # SQLite would run this trigger before 027's, so it leaves that case to it.
        row = _FUNCTIONS[function][0]
        action = (
            f"WHEN {_TRIMMED.format(schema='', row=row)} AND NOT EXISTS (SELECT 1 "
            f"FROM cases AS d WHERE d.case_id = {row}.case_id "
            "AND d.deleting_since IS NOT NULL) "
            "BEGIN SELECT RAISE(ABORT, 'case_trimmed'); END"
        )
    op.execute(f"CREATE TRIGGER {name} BEFORE {event} ON {table} FOR EACH ROW {action}")


def _drop_trigger(name: str, table: str) -> None:
    op.execute(f"DROP TRIGGER {name}{f' ON {table}' if _is_pg() else ''}")


def _replace_archives_trigger(columns: Sequence[str]) -> None:
    """030's update trigger, by its spelling, for ``columns``."""
    name = f"deleting_{ARCHIVES}_update"
    _drop_trigger(name, ARCHIVES)
    action = (
        "EXECUTE FUNCTION public.refuse_marked_case_row()"
        if _is_pg()
        else "WHEN (EXISTS (SELECT 1 FROM cases AS d WHERE d.case_id IN "
        "(NEW.case_id, OLD.case_id) AND d.deleting_since IS NOT NULL)) "
        "BEGIN SELECT RAISE(ABORT, 'case_being_deleted'); END"
    )
    op.execute(
        f"CREATE TRIGGER {name} BEFORE UPDATE OF {', '.join(columns)} ON {ARCHIVES} "
        f"FOR EACH ROW {action}"
    )


def upgrade() -> None:
    """``cases`` first, then the others by name: 027's order of locks."""
    if _is_pg():
        _create_functions()
    _create_trigger(
        "trimmed_cases_update",
        f"UPDATE OF {', '.join(_CONTENT)}",
        "cases",
        "refuse_trimmed_case_content",
    )
    for table in _ROWS:
        if table == ARCHIVES:
            for column in COLUMNS:
                op.add_column(
                    table,
                    sa.Column(column, sa.DateTime(timezone=True), nullable=True),
                )
            _replace_archives_trigger([*_ARCHIVES_AT_030, *COLUMNS])
        _create_trigger(
            f"trimmed_{table}_insert", "INSERT", table, "refuse_trimmed_case_row"
        )


def downgrade() -> None:
    """In the same order. A trigger goes before the columns it names."""
    _drop_trigger("trimmed_cases_update", "cases")
    for table in _ROWS:
        _drop_trigger(f"trimmed_{table}_insert", table)
        if table == ARCHIVES:
            _replace_archives_trigger(_ARCHIVES_AT_030)
            for column in reversed(COLUMNS):
                op.drop_column(table, column)
    if _is_pg():
        for function in _FUNCTIONS:
            op.execute(f"DROP FUNCTION public.{function}()")
