"""030_case_archives

Where a finished case's archiving is recorded (#3576, ADR-014):
``cases.archived_at``, set while the case is archived; ``cases.archive_undone_at``,
when an operator last undid it; and ``case_archives``, one row per finished
archive. Both columns are NULL on every row, and nothing sets or reads them, or
the table, yet.

**A case being deleted takes none of it.** The new columns join the update
trigger that revision 027 gave ``cases``, which is created again because it names
its columns. ``case_archives`` holds a case's rows, so it gets 027's insert and
update triggers; a DELETE is never refused.

``case_archives`` goes with its case and its enterprise, and on PostgreSQL gets
the plain tenant policy. Like ``turn_receipts`` it has no ``organization_id``.

``downgrade()`` drops the table and the columns, with what they hold, and puts
back 027's trigger.

Revision ID: b2c832d96f73
Revises: c7d41e9a52b8
Create Date: 2026-12-31 12:00:00
"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "b2c832d96f73"  # pragma: allowlist secret
down_revision: Union[str, None] = "c7d41e9a52b8"  # pragma: allowlist secret
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "case_archives"
COLUMNS = ("archived_at", "archive_undone_at")

#: What 027's update trigger on ``cases`` names, in its order: every column but
#: the ``ON DELETE SET NULL`` keys, which have triggers of their own.
_CASES_AT_027 = """
    case_id enterprise_id user_id title description state source
    investigation_strategy current_turn turns_without_progress version
    closure_reason last_activity_at resolved_at closed_at disposition_eligibility
    inquiry problem_verification working_conclusion root_cause_conclusion
    escalation_state documentation progress metadata created_at updated_at
    deleting_since
""".split()


def _is_pg() -> bool:
    return op.get_context().dialect.name == "postgresql"


def _create_trigger(name: str, event: str, table: str, when: str, function: str):
    """One of 027's triggers, by its spelling: PostgreSQL calls 027's function,
    and SQLite aborts with the refusal's name."""
    action = (
        f"EXECUTE FUNCTION public.{function}()"
        if _is_pg()
        else "BEGIN SELECT RAISE(ABORT, 'case_being_deleted'); END"
    )
    op.execute(
        f"CREATE TRIGGER {name} BEFORE {event} ON {table} FOR EACH ROW "
        f"{f'WHEN ({when}) ' if when else ''}{action}"
    )


def _replace_cases_trigger(columns: Sequence[str]) -> None:
    name = "deleting_cases_update"
    op.execute(f"DROP TRIGGER {name}{' ON cases' if _is_pg() else ''}")
    _create_trigger(
        name,
        f"UPDATE OF {', '.join(columns)}",
        "cases",
        "OLD.deleting_since IS NOT NULL",
        "refuse_marked_case",
    )


def upgrade() -> None:
    """Add the columns and the table, each under 027's triggers."""
    for column in COLUMNS:
        op.add_column(
            "cases", sa.Column(column, sa.DateTime(timezone=True), nullable=True)
        )
    _replace_cases_trigger([*_CASES_AT_027, *COLUMNS])

    archives = op.create_table(
        TABLE,
        sa.Column("archive_id", sa.String(length=36), nullable=False),
        sa.Column("enterprise_id", sa.String(length=36), nullable=False),
        sa.Column("case_id", sa.String(length=36), nullable=False),
        sa.Column("manifest_hash", sa.String(length=64), nullable=False),
        sa.Column("written_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("trimmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["case_id"], ["cases.case_id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["enterprise_id"], ["enterprises.enterprise_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("archive_id"),
    )
    for column in ("enterprise_id", "case_id"):
        op.create_index(f"ix_{TABLE}_{column}", TABLE, [column])
    for event, rows in (
        ("INSERT", "NEW.case_id"),
        (f"UPDATE OF {', '.join(archives.c.keys())}", "NEW.case_id, OLD.case_id"),
    ):
        _create_trigger(
            f"deleting_{TABLE}_{event.split()[0].lower()}",
            event,
            TABLE,
            # On PostgreSQL the function looks the case up.
            (
                ""
                if _is_pg()
                else f"EXISTS (SELECT 1 FROM cases AS d WHERE d.case_id IN ({rows}) "
                "AND d.deleting_since IS NOT NULL)"
            ),
            "refuse_marked_case_row",
        )
    if _is_pg():
        op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {TABLE}_tenant_isolation ON {TABLE} USING "
            "(enterprise_id = current_setting('app.current_enterprise_id', true))"
        )


def downgrade() -> None:
    """The table takes its triggers, indexes and policy with it. The trigger on
    ``cases`` is replaced before the columns it names are dropped."""
    op.drop_table(TABLE)
    _replace_cases_trigger(_CASES_AT_027)
    for column in reversed(COLUMNS):
        op.drop_column("cases", column)
