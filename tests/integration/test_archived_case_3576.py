"""An archived case (``cases.archived_at``, #3576) below the routes: lists,
search, saves, the background notice, the operator's commands and the writes
that stay allowed.

On the three repositories: in memory, and SQLite and PostgreSQL (CI's postgres
job) in the migrated world of ``test_deletion_mark_triggers``. Nothing in the
product sets the mark yet, so a test does, as the job will: with the version
raised. The routes are in ``api/test_marked_case_routes_3566.py``.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from faultmaven.cli.backfill_case_outcome import backfill_case_outcome
from faultmaven.cli.reassign_cases import _apply, _swept_case_ids
from faultmaven.core.investigation.milestone_engine.engine import MilestoneEngine
from faultmaven.exceptions import CaseArchivedError
from faultmaven.infrastructure.persistence import database
from faultmaven.models.api_models import CaseListFilter, CaseSearchRequest
from faultmaven.modules.agent.domain.services.investigation_service.service import (
    InvestigationService,
)
from faultmaven.modules.case.contracts import CaseState, ClosureReason
from faultmaven.modules.case.domain.services.case_service import CaseService
from faultmaven.modules.case.exceptions import StaleCaseException
from faultmaven.modules.case.infrastructure.case_repository import (
    InMemoryCaseRepository,
)
from faultmaven.modules.case.infrastructure.sessionless_case_repository import (
    SessionlessCaseRepository,
)
from faultmaven.modules.knowledge.domain.models.conversion import CaseConversionRequest
from tests.case_builders import make_case
from tests.integration.test_deletion_mark_triggers import (  # noqa: F401
    _TABLES,
    world,
)
from tests.unit.modules.case.test_case_driver_1898 import _Accounts, _Shares, _Teams

pytestmark = [pytest.mark.integration]

NOW = datetime.now(timezone.utc)


class _Stored:
    """A repository, its mark, and three closed cases of one creator that one
    driver drives: ``archived``, ``kept`` and ``third``."""

    def __init__(self, repository, mark, enterprise, creator, driver):
        self.repository, self.mark = repository, mark
        self.enterprise, self.creator, self.driver = enterprise, creator, driver
        self.archived, self.kept, self.third = self.cases = [
            make_case(
                user_id=creator,
                driver_id=driver,
                enterprise_id=enterprise,
                title="Checkout latency",
                source="slack",
                state=CaseState.CLOSED,
                closure_reason=ClosureReason.INQUIRY_ONLY,
                created_at=NOW - timedelta(days=100),
                closed_at=NOW - timedelta(days=99),
            )
            for _ in range(3)
        ]
        self.ids = [c.case_id for c in self.cases]
        self.service = CaseService(
            repository,
            team_service=_Teams({"t1": {creator, driver}}),
            share_repository=_Shares({c: {"t1"} for c in self.ids}, []),
            account_reader=_Accounts(),
        )
        self.service._accounts = AsyncMock(return_value={})

    async def load(self, case):
        return await self.repository.get(case.case_id)


async def _in_memory():
    repository = InMemoryCaseRepository()
    get = repository.get

    async def a_copy(case_id):
        """As a database loads it: this store hands out the case it holds."""
        return (await get(case_id)).model_copy(deep=True)

    repository.get = a_copy

    async def mark(case):
        held = repository._cases[case.case_id]
        held.archived_at, held.version = NOW, held.version + 1

    return _Stored(repository, mark, "ent_driver_0001", "u_creator", "u_driver")


async def _in_sql(world, monkeypatch):  # noqa: F811
    enterprise, people = world.other["enterprise_id"], []
    for _ in range(2):
        user = world.row("users", {"enterprise_id": enterprise})
        await world.owner.run(insert(_TABLES["users"]).values(user))
        people.append(user["user_id"])
    sessions = async_sessionmaker(world.engine, expire_on_commit=False)
    monkeypatch.setattr(database, "_session_factory", sessions)

    async def mark(case):
        await world.run(
            "UPDATE cases SET archived_at = :now, version = version + 1 "
            "WHERE case_id = :c",
            {"now": NOW, "c": case.case_id},
        )

    return _Stored(SessionlessCaseRepository(), mark, enterprise, *people)


async def _lists_leave_it_out(stored):
    repository, service = stored.repository, stored.service
    for case in stored.cases:
        await repository.save(case)
    await stored.mark(stored.archived)
    shown = sorted(stored.ids[1:])

    shared = {"shared_case_ids": stored.ids, "driven_only": True}
    for cases, total in (
        await repository.list(source="slack"),
        await repository.list(user_id=stored.creator),
        await repository.list(user_id=stored.driver, **shared),
        await repository.search("latency", user_id=stored.creator),
        await repository.search("latency", user_id=stored.driver, **shared),
        await service.list_user_cases(stored.creator),
    ):
        assert (sorted(c.case_id for c in cases), total) == (shown, 2)
    # The page is cut from the same rows the count is.
    page, total = await repository.list(user_id=stored.creator, limit=1, offset=1)
    assert (len(page), total) == (1, 2)
    assert await service.count_user_cases(stored.creator) == 2
    for query in ("latency", stored.archived.case_id):
        found = await service.search_cases(
            CaseSearchRequest(query=query), stored.creator
        )
        assert stored.archived.case_id not in [c.case_id for c in found]
    # The operator's list keeps it, and nothing a request can carry asks for it.
    listed, total = await service.list_all_cases(CaseListFilter(source="slack"))
    assert (sorted(c.case_id for c in listed), total) == (sorted(stored.ids), 3)
    assert "include_archived" not in CaseListFilter.model_fields


async def _takes_no_save(stored):
    repository, archived = stored.repository, stored.archived
    await repository.save(archived)
    held = await stored.load(archived)
    await stored.mark(archived)
    before = await stored.load(archived)
    assert before.archived_at == NOW

    with pytest.raises(StaleCaseException):
        await repository.save(held)
    fresh = await stored.load(archived)
    fresh.title = "Renamed"
    with pytest.raises(CaseArchivedError):
        await repository.save(fresh)
    assert fresh.updated_at == before.updated_at, "the save's stamps are put back"
    # The mark can land after the first check; the metadata write asks again.
    with pytest.raises(CaseArchivedError):
        await stored.service._write_metadata(
            archived.case_id, {"title": "Renamed"}, stored.driver
        )
    after = await stored.load(archived)
    assert after.model_dump() == before.model_dump()


async def _takes_no_notice(stored):
    """The runbook's completion notice loads the case afresh. On an archived
    one it is skipped, not tried and refused."""
    conversion = MagicMock()
    conversion.convert_from_case = AsyncMock(return_value=MagicMock(drafts=[]))
    engine = MilestoneEngine(
        MagicMock(), stored.repository, investigation_tools=MagicMock()
    )
    for case in (stored.archived, stored.kept):
        await stored.repository.save(case)
    await stored.mark(stored.archived)
    version = (await stored.load(stored.archived)).version
    save = stored.repository.save = AsyncMock(side_effect=stored.repository.save)
    written = {}
    for case in (stored.archived, stored.kept):
        await engine.runbooks._run_runbook_conversion(
            conversion,
            CaseConversionRequest(
                case_id=case.case_id, title="t", description="d", scope="global"
            ),
            stored.creator,
            None,
            committed=AsyncMock(return_value=None)(),
        )
        written[case.case_id] = len((await stored.load(case)).messages)
    assert written == {stored.archived.case_id: 0, stored.kept.case_id: 1}
    assert [c.args[0].case_id for c in save.await_args_list] == [stored.kept.case_id]
    assert (await stored.load(stored.archived)).version == version


async def _is_passed_over_by_the_backfill(stored, capsys):
    """Archived before its load, and between its load and its write."""
    for case in stored.cases:
        await stored.repository.save(case)
    await stored.mark(stored.archived)
    write = stored.repository.save_progress

    async def save_progress(case):
        if case.case_id == stored.third.case_id and not case.archived_at:
            await stored.mark(case)
        return await write(case)

    stored.repository.save_progress = save_progress
    stored.repository.list_all_case_ids = AsyncMock(return_value=stored.ids)

    code = await backfill_case_outcome(
        enterprise_id=None, dry_run=False, repository=stored.repository
    )

    out = capsys.readouterr().out
    assert code == 0, out
    assert "written: 1 (" in out and "Archived:     2 " in out, out
    listed = out.split("Archived:")[1]
    assert stored.archived.case_id in listed and stored.third.case_id in listed
    records = [(await stored.load(c)).progress.outcome for c in stored.cases]
    assert [r is not None for r in records] == [False, True, False]


async def _still_gives_up_its_driver(stored):
    """A team left, and an account deactivated."""
    for case in (stored.archived, stored.third):
        await stored.repository.save(case)
        await stored.mark(case)
    stored.service.share_repository.shares = {stored.archived.case_id: {"t1"}}

    left = await stored.service.release_drivers_for_team_leave(
        enterprise_id=stored.enterprise, team_id="t1", user_id=stored.driver
    )
    assert left == 1
    assert (await stored.load(stored.archived)).driver_id is None
    assert (await stored.load(stored.third)).driver_id == stored.driver

    gone = await stored.service.release_drivers_for_deactivation(
        user_id=stored.driver, actor_user_id=None
    )
    assert gone == 1
    third = await stored.load(stored.third)
    assert third.driver_id is None and third.archived_at == NOW


@pytest.mark.parametrize(
    "check",
    [
        _lists_leave_it_out,
        _takes_no_save,
        _takes_no_notice,
        _is_passed_over_by_the_backfill,
        _still_gives_up_its_driver,
    ],
)
class TestAnArchivedCase:
    async def _run(self, check, stored, capsys):
        more = [capsys] if check is _is_passed_over_by_the_backfill else []
        await check(stored, *more)

    async def test_in_memory(self, check, capsys):
        await self._run(check, await _in_memory(), capsys)

    async def test_in_sql(self, check, world, monkeypatch, capsys):  # noqa: F811
        await self._run(check, await _in_sql(world, monkeypatch), capsys)


async def test_an_operator_still_lists_and_reassigns_it(
    world, monkeypatch  # noqa: F811
):
    stored = await _in_sql(world, monkeypatch)
    archived = stored.archived
    await stored.repository.save(archived)
    await stored.mark(archived)

    if world.engine.dialect.name == "postgresql":
        page = "SELECT case_id FROM admin_case_metadata_page(NULL, 'slack', 1000, 0)"
        async with world.engine.connect() as conn:
            assert archived.case_id in (await conn.execute(text(page))).scalars().all()
    assert await _swept_case_ids(stored.enterprise, stored.creator) == {
        archived.case_id
    }
    await _apply(
        enterprise_id=stored.enterprise,
        case_ids=[archived.case_id],
        from_user_id=stored.creator,
        to_user_id=stored.driver,
        team_ids=[],
        revoke_team_ids=[],
        actor="tester@host",
    )
    moved = await stored.load(archived)
    assert moved.user_id == stored.driver and moved.archived_at == NOW


async def test_the_service_refuses_its_turn_before_the_cap_is_charged():
    """The route refuses first; this is for any other caller of the turn."""
    case = make_case(user_id="u_creator")
    service = SimpleNamespace(turn_cap=SimpleNamespace(reserve=AsyncMock()))
    payload = SimpleNamespace(query="why?", has_attachments=False)
    turn = {"case_id": case.case_id, "payload": payload, "user_id": "u_creator"}
    gate = InvestigationService._verify_access_and_reserve

    await gate(service, case=case, **turn)
    service.turn_cap.reserve.assert_awaited_once()
    case.archived_at = NOW
    with pytest.raises(CaseArchivedError):
        await gate(service, case=case, **turn)
    service.turn_cap.reserve.assert_awaited_once()
