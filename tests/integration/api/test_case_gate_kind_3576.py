"""A case's gate says whether a delete or archiving holds it (#3576), at the API.

Every write route is driven against each kind of gate, over the real routers,
``CaseService`` and lease (FakeRedis, as standalone runs it), in the world of
``test_marked_case_routes_3566.py``. The writes that hold the case's lease are
found by what they answer, so a new write route fails here until it is decided.
The turn runs in the world of ``test_turn_receipt_1888.py``, behind the
middleware. The gate itself: ``test_inflight_record_2096.py``.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import fakeredis
import fakeredis.aioredis as fakeredis_aio
import pytest

from faultmaven.api.middleware.deduplication import DeduplicationMiddleware
from faultmaven.api.middleware.idempotency import IdempotencyMiddleware
from faultmaven.api.middleware.route_policy import declare_route_policy
from faultmaven.api.v1 import dependencies
from faultmaven.config.idempotency_key import IDEMPOTENCY_REPLAYED_HEADER
from faultmaven.config.protection import get_production_protection_settings
from faultmaven.exceptions import (
    CASE_ARCHIVE_IN_PROGRESS,
    CASE_ARCHIVED,
    CASE_DELETE_IN_PROGRESS,
)
from faultmaven.infrastructure.concurrency import inflight
from faultmaven.infrastructure.concurrency.inflight import (
    CASE_WORK_IN_PROGRESS,
    CaseDeleteGate,
    CaseWorkInProgress,
)
from faultmaven.modules.case.api.routes import cases as cases_module
from faultmaven.modules.case.contracts import CaseState
from faultmaven.modules.report.api import routes as report_routes
from faultmaven.modules.report.domain.services.report_generation_service import (
    ReportGenerationService,
)
from tests.integration.api.test_marked_case_routes_3566 import (  # noqa: F401
    _BODIES,
    _DELETE,
    _DETAIL,
    _refusal,
    _routes_naming_a_case,
    _tenant,
    marked,
    world,
)
from tests.unit.modules.case.test_case_driver_1898 import CASE_ID, ENTERPRISE, _case
from tests.unit.modules.case.test_turn_receipt_1888 import (  # noqa: F401
    ENTERPRISE as TURN_ENTERPRISE,
)
from tests.unit.modules.case.test_turn_receipt_1888 import (  # noqa: F401
    KEY,
    OWNER,
    QUERY,
    _investigating_case,
)
from tests.unit.modules.case.test_turn_receipt_1888 import (
    world as turn_world,  # noqa: F401
)

pytestmark = [pytest.mark.integration]

GATE = (ENTERPRISE, CASE_ID)
_TURN = ("POST", "/cases/{case_id}/turns")
_TITLE = ("POST", "/cases/{case_id}/title")
#: The writes that change what an archive holds and raise no version.
CONTENT_WRITES = [
    ("PUT", "/cases/{case_id}"),
    ("POST", "/cases/{case_id}/close"),
    ("POST", "/cases/{case_id}/reports"),
    ("POST", "/reports/generate"),
    ("PUT", "/reports/{report_id}"),
    ("DELETE", "/reports/{report_id}"),
    ("POST", "/reports/{report_id}/link-case"),
]
_GENERATE = CONTENT_WRITES[2:4]  # served for a closed case only
#: Writes that hold no lease: each raises the case's version, or changes nothing
#: that an archive holds.
NO_LEASE = {
    ("PATCH", "/cases/{case_id}/evidence/{evidence_id}/classification"),
    ("PUT", "/cases/{case_id}/driver"),
    ("POST", "/cases/{case_id}/team-shares"),
    ("DELETE", "/cases/{case_id}/team-shares/{team_id}"),
    ("POST", "/cases/sessions/{session_id}/resume/{case_id}"),
}
#: What the gate's holder is, to what a write that meets it answers.
ANSWERS = {
    "begin": (409, CASE_DELETE_IN_PROGRESS, None),
    "begin_archiving": (503, CASE_ARCHIVE_IN_PROGRESS, "30"),
}


@pytest.fixture
async def gated(marked):  # noqa: F811
    """``marked`` with a lease store. ``seed(route)`` puts the case in a state that
    takes the route's write; ``write(route)`` sends it after that."""
    repository = marked.repository
    marked.redis = fakeredis_aio.FakeRedis(decode_responses=True)
    marked.gate = marked.service.delete_gate = CaseDeleteGate(marked.redis)
    marked.app.state.redis_client = marked.redis
    reports = ReportGenerationService(case_repository=repository)
    marked.app.state.report_generation_service = reports
    marked.app.dependency_overrides[report_routes.get_report_generation_service] = (
        lambda: reports
    )
    report = (await repository.get_report("r1")).model_copy()

    async def seed(route):
        ended = route in _GENERATE
        repository._cases.clear()
        repository._reports.clear()
        repository._store_report(report.model_copy())
        await _case(repository, state=CaseState.CLOSED if ended else CaseState.INQUIRY)
        marked.before = await stored()

    async def write(route):
        await seed(route)
        return await marked.ask(*route)

    async def stored():
        rows = await repository.get_reports(case_id=CASE_ID, include_history=True)
        case = await repository.get(CASE_ID)
        return case.model_dump_json(), [r.model_dump_json() for r in rows]

    marked.seed, marked.write, marked.stored = seed, write, stored
    yield marked
    assert GATE not in inflight._LEASES
    assert not await marked.redis.zcard(inflight.lease_key(GATE))


def _said(answer):
    return *_refusal(answer), answer.headers.get("Retry-After")


@pytest.mark.parametrize("begin", ANSWERS)
async def test_every_write_that_holds_the_lease_is_told_what_holds_the_gate(
    gated, begin
):
    from faultmaven.main import app

    writes = {r for r in _routes_naming_a_case(app) if r[0] != "GET"} - {_DELETE}
    held = await getattr(gated.gate, begin)(GATE)

    refused = set()
    for route in sorted(writes):
        answer = await gated.write(route)
        if _said(answer) == ANSWERS[begin]:
            assert await gated.stored() == gated.before, route
            refused.add(route)

    assert refused == {_TURN, _TITLE, *CONTENT_WRITES}
    assert writes - refused == NO_LEASE
    detail = (await gated.ask(*_DETAIL)).json()
    assert detail["deleting"] is (begin == "begin")
    assert detail["archive"] is None
    assert _refusal(await gated.ask(*_DELETE)) == (409, CASE_WORK_IN_PROGRESS)

    status, code, _ = ANSWERS[begin]
    paths = app.openapi()["paths"]
    for method, path in refused:
        said = paths[f"/api/v1{path}"][method.lower()]["responses"][str(status)]
        assert f"`{code}`" in said["description"], (method, path)
        assert "Retry-After" in said["headers"], (method, path)
        codes = said["headers"]["x-error-code"]["schema"].get("enum", [code])
        assert code in codes, (method, path)

    await held.end(deleted=False)
    for route in CONTENT_WRITES:
        assert (await gated.write(route)).status_code < 300, route


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("route", CONTENT_WRITES, ids=" ".join)
async def test_neither_a_delete_nor_archiving_starts_beside_a_write(
    gated, monkeypatch, route, fails
):
    """Asked from inside every write to the store; the lease goes when the
    request ends, however it ends."""
    asked = []

    def watched(name):
        real = getattr(gated.repository, name)

        async def write(*args, **kwargs):
            for begin in ANSWERS:
                with pytest.raises(CaseWorkInProgress):
                    await getattr(gated.gate, begin)(GATE)
            asked.append(name)
            if fails:
                raise ConnectionError("the store failed")
            return await real(*args, **kwargs)

        monkeypatch.setattr(gated.repository, name, write)

    await gated.seed(route)
    for name in (
        "save",
        "update_metadata_fields",
        "add_report",
        "update_report",
        "delete_report",
    ):
        watched(name)

    answer = await gated.ask(*route)

    assert asked, answer.text
    assert (answer.status_code < 300) is not fails, answer.text
    if route[1].endswith("/close") and not fails:
        assert set(asked) == {"save", "update_report"}
    for begin in ANSWERS:
        await (await getattr(gated.gate, begin)(GATE)).end(deleted=False)


@pytest.mark.parametrize("route", CONTENT_WRITES, ids=" ".join)
async def test_a_case_archived_before_the_lease_landed_is_not_written(
    gated, monkeypatch, route
):
    """The mark lands, and archiving lets its gate go, between the request's
    first read of the case and its lease."""
    real = dependencies.hold_case

    async def hold_case(redis, key):
        case = await gated.repository.get(CASE_ID)
        case.archived_at = datetime.now(timezone.utc)
        gated.before = await gated.stored()
        return await real(redis, key)

    monkeypatch.setattr(dependencies, "hold_case", hold_case)

    assert _refusal(await gated.write(route)) == (409, CASE_ARCHIVED)
    assert await gated.stored() == gated.before


async def test_with_the_lease_store_down_each_write_goes_on_as_before(gated):
    server = fakeredis.FakeServer()
    server.connected = False
    down = fakeredis_aio.FakeRedis(server=server, decode_responses=True)
    for redis in (down, None):
        gated.app.state.redis_client = redis
        gated.service.delete_gate = CaseDeleteGate(redis)
        for route in CONTENT_WRITES:
            assert (await gated.write(route)).status_code < 300, route
        assert (await gated.ask(*_DETAIL)).json()["deleting"] is False


async def test_a_title_call_held_off_by_archiving_calls_no_model(gated, monkeypatch):
    generate = AsyncMock()
    monkeypatch.setattr(cases_module, "_generate_and_persist_title", generate)
    held = await gated.gate.begin_archiving(GATE)

    assert _said(await gated.write(_TITLE)) == ANSWERS["begin_archiving"]

    generate.assert_not_awaited()
    await held.end(deleted=False)


def _behind_the_middleware(app, redis):
    app.add_middleware(IdempotencyMiddleware, redis_client=redis)
    app.add_middleware(
        DeduplicationMiddleware,
        settings=get_production_protection_settings(),
        redis_client=redis,
    )


async def test_the_same_write_sent_again_after_archiving_is_not_held_off(gated):
    """Neither the deduplication nor the idempotency middleware holds it off."""
    _behind_the_middleware(gated.app, gated.redis)
    for route in CONTENT_WRITES:
        held = await gated.gate.begin_archiving(GATE)
        for _ in range(2):
            assert _said(await gated.write(route)) == ANSWERS["begin_archiving"]
        await held.end(deleted=False)
        assert (await gated.write(route)).status_code < 300, route


async def test_a_keyed_turn_held_off_by_archiving_runs_once_when_sent_again(
    turn_world,  # noqa: F811
):
    world, app = turn_world, turn_world.app  # noqa: F811
    declare_route_policy(app, "/api/v1/cases/{case_id}/turns", never_replayed=True)
    _behind_the_middleware(app, world.redis)
    case = _investigating_case()
    await world.seed(case)

    async def stored():  # a load fills in the time the statement was confirmed
        return (await world.committed()).model_dump(exclude={"inquiry"})

    before = await stored()
    key = (TURN_ENTERPRISE, case.case_id)
    held = await CaseDeleteGate(world.redis).begin_archiving(key)

    async def turn():
        return await world.client.post(
            f"/api/v1/cases/{case.case_id}/turns",
            data=QUERY,
            headers={"Idempotency-Key": KEY, "Authorization": f"Bearer {OWNER}"},
        )

    for _ in range(2):
        assert _said(await turn()) == ANSWERS["begin_archiving"]
    assert await stored() == before
    assert await world.receipts() == []
    world.reserve.assert_not_awaited()
    world.generate.assert_not_awaited()

    await held.end(deleted=False)
    ran, replayed = await turn(), await turn()
    assert ran.status_code == replayed.status_code == 200, ran.text
    assert IDEMPOTENCY_REPLAYED_HEADER not in ran.headers
    assert replayed.headers[IDEMPOTENCY_REPLAYED_HEADER] == "true"
    assert ran.json()["agent_response"] == replayed.json()["agent_response"]
    assert len(await world.receipts()) == 1
    world.reserve.assert_awaited_once()
    world.generate.assert_awaited_once()
