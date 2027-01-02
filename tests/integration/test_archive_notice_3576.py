"""The date a case will be archived (#3576), from the case as each of the three
repositories loads it, and in ``GET /cases/{case_id}``. The undo itself is
in ``test_undo_archiving_3576.py``: here a test writes its time.
"""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from faultmaven.config.settings import get_settings
from faultmaven.modules.case.api.routes import cases as case_routes
from faultmaven.modules.case.contracts import (
    CaseDriverChange,
    CaseDriverChangeReason,
    MessageRowKind,
    append_message_row,
)
from faultmaven.modules.case.domain.models.archiving import archive_notice
from faultmaven.modules.case.domain.models.lifecycle import CaseState
from tests.integration.test_archived_case_3576 import _in_memory, _in_sql
from tests.integration.test_deletion_mark_triggers import (  # noqa: F401
    world as sql_world,
)
from tests.unit.modules.case.api.test_case_route_refusal_labels_2806 import (  # noqa: F401
    _tenant,
    world,
)
from tests.unit.modules.case.test_case_driver_1898 import CASE_ID, DRIVER, _case

pytestmark = [pytest.mark.integration]

NINETY = timedelta(days=90)


async def _the_date_follows_the_stored_case(stored, undo):
    case = stored.kept

    async def shown():
        loaded = await stored.load(case)
        far = loaded.closed_at.replace(tzinfo=timezone.utc) + 400 * timedelta(days=1)
        return archive_notice(loaded, start=date(2020, 1, 1), now=far)

    await stored.repository.save(case)
    ended = case.closed_at
    assert await shown() == ended + NINETY

    # A question on the finished case, and the answer to it a day later.
    held = await stored.load(case)
    asked = ended + timedelta(days=3, microseconds=600_000)
    for kind, at in (
        (MessageRowKind.USER_TURN, asked),
        (MessageRowKind.AGENT_ANSWER, asked + timedelta(days=1)),
    ):
        row = append_message_row(held, kind, "why?", turn_number=1)
        row["created_at"] = at.isoformat()
    await stored.repository.save(held)
    assert await shown() == asked + NINETY

    # A hand-off writes no turn.
    held = await stored.load(case)
    change = CaseDriverChange(
        case_id=case.case_id,
        enterprise_id=stored.enterprise,
        from_driver_id=stored.driver,
        to_driver_id=stored.creator,
        reason=CaseDriverChangeReason.REASSIGNED,
        actor_user_id=stored.driver,
    )
    assert await stored.repository.reassign_driver(
        case.case_id, driver_id=None, expected_version=held.version, change=change
    )
    assert (await stored.load(case)).effective_driver_id == stored.creator
    assert await shown() == asked + NINETY

    held = await stored.load(case)
    undone = ended + timedelta(days=10)
    await undo(case.case_id, undone)
    assert await shown() == undone + NINETY
    # The save of a case loaded before the undo keeps it.
    held.title = "Renamed"
    await stored.repository.save(held)
    assert (await stored.load(case)).title == "Renamed"
    assert await shown() == undone + NINETY


async def test_the_date_in_memory():
    stored = await _in_memory()

    async def undo(case_id, at):
        stored.repository._cases[case_id].archive_undone_at = at

    await _the_date_follows_the_stored_case(stored, undo)


async def test_the_date_in_sql(sql_world, monkeypatch):  # noqa: F811
    async def undo(case_id, at):
        await sql_world.run(
            "UPDATE cases SET archive_undone_at = :at WHERE case_id = :c",
            {"at": at, "c": case_id},
        )

    stored = await _in_sql(sql_world, monkeypatch)
    await _the_date_follows_the_stored_case(stored, undo)


async def test_the_case_route_shows_the_date(world, monkeypatch):  # noqa: F811
    """The case ended on 2026-01-02, so the date is 2026-04-02."""
    held = await _case(world.repository, driver_id=DRIVER, state=CaseState.CLOSED)
    clock = SimpleNamespace(now=lambda tz: datetime(2026, 3, 19, tzinfo=tz))
    monkeypatch.setattr(case_routes, "datetime", clock)

    async def detail():
        answer = await world.call("GET", "/cases/{id}", as_user=DRIVER)
        assert answer.status_code == 200, answer.text
        return answer.json()

    before = await detail()
    assert before["archives_at"] is None

    monkeypatch.setattr(get_settings().case, "archiving_start_date", date(2026, 1, 1))
    assert await detail() == before | {"archives_at": "2026-04-02T00:00:00Z"}

    async def deleting(*_):
        return True

    with monkeypatch.context() as patched:  # a delete that has not marked it yet
        patched.setattr(world.service, "delete_in_progress", deleting)
        assert await detail() == before | {"deleting": True}
    held.archived_at = datetime(2026, 4, 3, tzinfo=timezone.utc)
    assert (await detail())["archives_at"] is None
