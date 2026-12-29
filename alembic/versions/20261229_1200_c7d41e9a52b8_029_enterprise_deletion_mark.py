"""029_enterprise_deletion_mark

``enterprises.deleting_since``: an erasure of the tenant has begun, and cannot be
withdrawn (#3569, ADR-022). NULL on every row, and nothing sets it yet. From the
mark on, no account moves into the enterprise or out of it (``account_anchor``).

A plain nullable column on both dialects, with no trigger: the enterprise's own
row still takes writes while it is erased.

Revision ID: c7d41e9a52b8
Revises: 6f9e0008ac1d
Create Date: 2026-12-29 12:00:00
"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "c7d41e9a52b8"  # pragma: allowlist secret
down_revision: Union[str, None] = "6f9e0008ac1d"  # pragma: allowlist secret
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "enterprises",
        sa.Column("deleting_since", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("enterprises", "deleting_since")
