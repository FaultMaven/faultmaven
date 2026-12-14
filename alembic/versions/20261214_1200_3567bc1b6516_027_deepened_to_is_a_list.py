"""027_deepened_to_is_a_list

A root a hypothesis is re-rooted past records the root it was deepened to in
``causal_nodes.metadata["deepened_to"]`` (#2036 D2.3). That was one id. A
root one hypothesis deepened past can become another hypothesis's root, and
that one can deepen it again, so it holds a list since #3425: the attach
writer appends, and every lineage read (the verdict floor, window 0's
relapse binding) matches any entry. The code reads only the list. This
revision rewrites every stored string value to a one-element list, so a
stored node neither breaks the writer's append nor drops out of a lineage.
A node with a list, or without the key, is not touched; a second run changes
nothing.

Rolling deploys
---------------

The API rolls, so a pod on the previous image can serve turns after this
revision has run and write a string again. Alembic never runs 027 again. The
attach writer turns such a string into a list the next time that root is
deepened; until then the lineage reads do not see it.

Row-level security
------------------

``causal_nodes`` is tenant-scoped. On PostgreSQL the UPDATE runs under
``SET LOCAL row_security = off``, restored to ``DEFAULT`` afterwards, as
revisions 007, 023 and 026 do and for the same reason: the migrating role owns
the table and is exempt, and a role the policy would filter raises instead of
rewriting one enterprise's rows and reporting success.

Downgrade
---------

Each list becomes its last entry, the value the scalar writer would have
left. An earlier deepening of the same root is lost, as it was before #3425.

Revision ID: 3567bc1b6516
Revises: 4492ab088c62
Create Date: 2026-12-14 12:00:00
"""

import logging
from typing import Sequence, Union

from sqlalchemy import text

from alembic import op

revision: str = "3567bc1b6516"  # pragma: allowlist secret
down_revision: Union[str, Sequence[str], None] = (
    "4492ab088c62"  # pragma: allowlist secret
)
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_log = logging.getLogger("alembic.runtime.migration")

ROW_SECURITY_OFF = "SET LOCAL row_security = off"
ROW_SECURITY_RESTORED = "SET LOCAL row_security TO DEFAULT"

#: Per dialect: a string ``deepened_to`` becomes a one-element list.
TO_LIST = {
    "sqlite": (
        "UPDATE causal_nodes SET metadata = json_set(metadata, '$.deepened_to', "
        "json_array(json_extract(metadata, '$.deepened_to'))) "
        "WHERE json_type(metadata, '$.deepened_to') = 'text'"
    ),
    "postgresql": (
        "UPDATE causal_nodes SET metadata = jsonb_set(metadata, "
        "'{deepened_to}', jsonb_build_array(metadata -> 'deepened_to')) "
        "WHERE jsonb_typeof(metadata -> 'deepened_to') = 'string'"
    ),
}

#: Per dialect: a non-empty list becomes its last entry.
TO_LAST = {
    "sqlite": (
        "UPDATE causal_nodes SET metadata = json_set(metadata, '$.deepened_to', "
        "json_extract(metadata, '$.deepened_to[#-1]')) "
        "WHERE json_type(metadata, '$.deepened_to') = 'array' "
        "AND json_array_length(metadata, '$.deepened_to') > 0"
    ),
    "postgresql": (
        "UPDATE causal_nodes SET metadata = jsonb_set(metadata, "
        "'{deepened_to}', (metadata -> 'deepened_to') -> -1) "
        "WHERE jsonb_typeof(metadata -> 'deepened_to') = 'array' "
        "AND jsonb_array_length(metadata -> 'deepened_to') > 0"
    ),
}


def _rewrite(statements: dict, what: str) -> None:
    """Run this dialect's statement, under ``row_security = off`` on
    PostgreSQL, and log how many nodes it rewrote."""
    dialect = op.get_context().dialect.name
    postgresql_dialect = dialect == "postgresql"
    if postgresql_dialect:
        op.execute(ROW_SECURITY_OFF)
    statement = text(statements[dialect])
    if op.get_context().as_sql:
        op.execute(statement)
    else:
        count = op.get_bind().execute(statement).rowcount
        _log.info("027: rewrote %d node(s) %s", count, what)
    if postgresql_dialect:
        op.execute(ROW_SECURITY_RESTORED)


def upgrade() -> None:
    """Every string ``deepened_to`` becomes a one-element list."""
    _rewrite(TO_LIST, "to a list")


def downgrade() -> None:
    """Every non-empty ``deepened_to`` list becomes its last entry."""
    _rewrite(TO_LAST, "to their last entry")
