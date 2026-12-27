"""028_deletion_marks_count

How many cases and knowledge items have been marked as being deleted for longer
than an interval, in every enterprise (#3566): two integers and no id, for
``GET /admin/config/status``.

A ``SECURITY DEFINER`` function, because row security shows the API's role one
enterprise at a time: bounded as revision 003 says, with 005's settings.
PostgreSQL only: on SQLite the application counts directly.

Revision ID: 6f9e0008ac1d
Revises: 13ef220cadf4
Create Date: 2026-12-27 18:00:00
"""

from typing import Sequence, Union

from alembic import op

revision: str = "6f9e0008ac1d"  # pragma: allowlist secret
down_revision: Union[str, None] = "13ef220cadf4"  # pragma: allowlist secret
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

FUNCTION = "public.deletion_marks_older_than(interval)"


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        CREATE FUNCTION public.deletion_marks_older_than(p_age interval)
        RETURNS TABLE (marked_cases bigint, marked_documents bigint)
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        SET row_security = off
        AS $$
            SELECT (SELECT count(*) FROM public.cases AS c
                     WHERE c.deleting_since < now() - p_age),
                   (SELECT count(*) FROM public.knowledge_items AS k
                     WHERE k.deleting_since < now() - p_age)
        $$
        """)
    op.execute(f"REVOKE ALL ON FUNCTION {FUNCTION} FROM PUBLIC")
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles
                        WHERE rolname = 'faultmaven_app') THEN
                GRANT EXECUTE ON FUNCTION {FUNCTION} TO faultmaven_app;
            END IF;
        END $$
        """)


def downgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.execute(f"DROP FUNCTION {FUNCTION}")
