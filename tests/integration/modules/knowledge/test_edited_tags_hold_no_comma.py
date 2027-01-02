"""An edit's tags are saved one label each, however the caller sends them.

A tag may not hold a comma: SQLite stores the list joined by commas, and
``KnowledgeItem`` refuses such a tag when a row is loaded. PostgreSQL stores a
real array, so a list entry ``"a,b"`` saved as sent made a row that no read
could load again. PostgreSQL is where that shows, through both edit routes.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from faultmaven.api.v1.utils.parsing import parse_comma_separated_tags
from faultmaven.modules.knowledge.api import routes
from tests.integration.modules.knowledge.test_vector_generation_2388 import (
    DOC,
    POSTGRES,
    _pack,
    _pg_factory,
    _row,
    _seed,
    _unit,
    _world,
    alembic_on,
    database_of_its_own,
)


@pytest.mark.unit
@pytest.mark.parametrize(
    "sent", ["db, pool,timeout", ["db, pool", "timeout"], ["db", "pool,", "timeout"]]
)
def test_a_string_and_a_list_mean_the_same_tags(sent):
    assert parse_comma_separated_tags(sent) == ["db", "pool", "timeout"]


def test_a_tag_that_is_not_text_is_kept_as_its_text():
    assert parse_comma_separated_tags([503, "", " istio "]) == ["503", "istio"]


@pytest.mark.postgres
@POSTGRES
async def test_a_document_still_loads_after_its_tags_are_edited(tmp_path):
    operator = SimpleNamespace(user_id="op", is_platform_admin=lambda: True)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    async with database_of_its_own(os.environ["DATABASE_URL"], "fm_tags") as url:
        result = alembic_on(url, "upgrade head")
        assert result.returncode == 0, result.stderr[-2000:]
        engine, sessions = await _pg_factory(url)
        try:
            world = _world(sessions, tmp_path)
            await _seed(world, _pack("v0", _unit(0.8, 0.6)))

            await routes.update_document(
                DOC,
                {"tags": ["db, pool", "timeout"]},
                request,
                knowledge_service=world.service,
                current_user=operator,
            )
            assert list((await _row(world)).tags) == ["db", "pool", "timeout"]

            answer = await routes.bulk_update_documents(
                request,
                {"document_ids": [DOC], "updates": {"tags": ["node,disk"]}},
                knowledge_service=world.service,
                current_user=operator,
            )
            assert answer["errors"] == []
            assert list((await _row(world)).tags) == ["node", "disk"]
        finally:
            await engine.dispose()
