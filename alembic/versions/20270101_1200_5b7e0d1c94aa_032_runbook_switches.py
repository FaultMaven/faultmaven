"""032_runbook_switches

Whether an investigation may search runbooks, and whether that includes the
built-in ones.

- ``cases``: two booleans, NOT NULL and true by default, so a case stored before
  this, or by a pod that does not know the columns, searches every runbook as it
  did. A case being deleted takes no change of them: they join 027's update
  trigger on ``cases``, which is created again because it names its columns. They
  are a setting, not content: an archive does not hold them, and revision 031's
  triggers, which name the columns an archive holds, do not change.
- ``users``: what the user's new cases start with. NULL is the deployment's
  default.

``downgrade()`` drops the four columns and puts the trigger back as it was.

Revision ID: 5b7e0d1c94aa
Revises: d63c5593fee4
Create Date: 2027-01-01 12:00:00
"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "5b7e0d1c94aa"  # pragma: allowlist secret
down_revision: Union[str, None] = "d63c5593fee4"  # pragma: allowlist secret
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COLUMNS = ("use_runbooks", "use_builtin_runbooks")

#: What the update trigger on ``cases`` names since 030, in its order.
_CASES_AT_030 = """
    case_id enterprise_id user_id title description state source
    investigation_strategy current_turn turns_without_progress version
    closure_reason last_activity_at resolved_at closed_at disposition_eligibility
    inquiry problem_verification working_conclusion root_cause_conclusion
    escalation_state documentation progress metadata created_at updated_at
    deleting_since archived_at archive_undone_at
""".split()


def _replace_cases_trigger(columns: Sequence[str]) -> None:
    """027's update trigger, by its spelling, for ``columns``."""
    pg = op.get_context().dialect.name == "postgresql"
    name = "deleting_cases_update"
    action = (
        "EXECUTE FUNCTION public.refuse_marked_case()"
        if pg
        else "BEGIN SELECT RAISE(ABORT, 'case_being_deleted'); END"
    )
    op.execute(f"DROP TRIGGER {name}{' ON cases' if pg else ''}")
    op.execute(
        f"CREATE TRIGGER {name} BEFORE UPDATE OF {', '.join(columns)} ON cases "
        f"FOR EACH ROW WHEN (OLD.deleting_since IS NOT NULL) {action}"
    )


def upgrade() -> None:
    for name in COLUMNS:
        op.add_column(
            "cases",
            sa.Column(name, sa.Boolean(), server_default="1", nullable=False),
        )
        op.add_column("users", sa.Column(name, sa.Boolean(), nullable=True))
    _replace_cases_trigger([*_CASES_AT_030, *COLUMNS])


def downgrade() -> None:
    """The trigger is replaced before the columns it names are dropped."""
    _replace_cases_trigger(_CASES_AT_030)
    for name in reversed(COLUMNS):
        op.drop_column("users", name)
        op.drop_column("cases", name)
