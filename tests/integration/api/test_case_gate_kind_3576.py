"""A case's gate says whether a delete or archiving holds it (#3576), at the API.

Every write route is driven against each kind of gate, over the real routers,
``CaseService`` and lease (FakeRedis, as standalone runs it), in the world of
``test_marked_case_routes_3566.py``. The writes that hold the case's lease are
found by what they answer, so a new write route fails here until it is decided.
The content writes are sent through the deduplication and idempotency middleware
too. The turn runs in the world of ``test_turn_receipt_1888.py``. The gate itself: ``test_inflight_record_2096.py``.
"""

from datetime import datetime, timezone
from inspect import getmembers, iscoroutinefunction
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import fakeredis
import fakeredis.aioredis as fakeredis_aio
import pytest
from sqlalchemy import text

from faultmaven.api.middleware.deduplication import DeduplicationMiddleware
from faultmaven.api.middleware.idempotency import IdempotencyMiddleware
from faultmaven.api.v1 import dependencies
from faultmaven.api.v1.auth_dependencies import (
    get_current_user_optional,
    require_authentication,
)
from faultmaven.config.idempotency_key import IDEMPOTENCY_REPLAYED_HEADER
from faultmaven.config.protection import get_production_protection_settings
from faultmaven.config.settings import get_settings
from faultmaven.core.investigation.terminal_transitions import execute_user_closure
from faultmaven.exceptions import (
    CASE_ARCHIVE_IN_PROGRESS,
    CASE_ARCHIVED,
    CASE_DELETE_IN_PROGRESS,
    CASE_TERMINAL,
    DUPLICATE_REQUEST,
    DatabaseUnavailable,
)
from faultmaven.infrastructure.concurrency import inflight
from faultmaven.infrastructure.concurrency.inflight import (
    CASE_WORK_IN_PROGRESS,
    CaseDeleteGate,
    CaseWorkInProgress,
)
from faultmaven.modules.auth.domain.services.auth_service import (
    RevocationStateUnknownError,
)
from faultmaven.modules.case.api import title_generation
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
from tests.utils import regex_only_sanitizer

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
MARKS = [
    ("archived_at", CASE_ARCHIVED),
    ("deleting_since", CASE_DELETE_IN_PROGRESS),
]
_GENERATE = CONTENT_WRITES[2:4]  # served for a closed case only
#: Writes that hold no lease: each raises the case's version, or changes nothing
#: that an archive holds (the runbook switches, which only an open case takes).
NO_LEASE = {
    ("PATCH", "/cases/{case_id}/evidence/{evidence_id}/classification"),
    ("PUT", "/cases/{case_id}/driver"),
    ("PUT", "/cases/{case_id}/runbook-use"),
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

    async def write(route, headers=None):
        await seed(route)
        return await marked.ask(*route, headers)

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


@pytest.mark.parametrize("begin", ANSWERS)
async def test_the_date_stays_while_archiving_holds_the_gate(gated, monkeypatch, begin):
    """A finished case that is due: a delete's gate takes the date off."""
    started = datetime(2026, 5, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(get_settings().case, "archiving_start_date", started.date())
    await gated.seed(_GENERATE[0])

    async def archives_at():
        return (await gated.ask(*_DETAIL)).json()["archives_at"]

    shown = await archives_at()
    assert datetime.fromisoformat(shown) == started
    held = await getattr(gated.gate, begin)(GATE)
    assert await archives_at() == (None if begin == "begin" else shown)
    await held.end(deleted=False)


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


@pytest.mark.parametrize("field, code", MARKS)
@pytest.mark.parametrize("route", [*CONTENT_WRITES, _TITLE], ids=" ".join)
async def test_a_case_marked_before_the_lease_landed_is_not_written(
    gated, monkeypatch, route, field, code
):
    """The mark lands, and its holder lets the gate go, between the request's
    first read of the case and its lease. No model is asked for a title."""
    real, generate = dependencies.hold_case, AsyncMock()
    monkeypatch.setattr(cases_module, "_generate_and_persist_title", generate)

    async def hold_case(redis, key):
        # a copy: a load is not the object the request read before
        case = (await gated.repository.get(CASE_ID)).model_copy(
            update={field: datetime.now(timezone.utc)}
        )
        gated.repository._cases[CASE_ID] = case
        gated.before = await gated.stored()
        return await real(redis, key)

    monkeypatch.setattr(dependencies, "hold_case", hold_case)

    assert _refusal(await gated.write(route)) == (409, code)
    assert await gated.stored() == gated.before
    generate.assert_not_awaited()


async def test_a_named_case_closed_before_the_lease_landed_keeps_its_title(
    gated, monkeypatch
):
    real, generate = dependencies.hold_case, AsyncMock()
    monkeypatch.setattr(cases_module, "_generate_and_persist_title", generate)

    async def hold_case(redis, key):
        await _case(gated.repository, state=CaseState.CLOSED)
        return await real(redis, key)

    monkeypatch.setattr(dependencies, "hold_case", hold_case)

    assert (await gated.write(_TITLE)).json()["title"] == "Checkout latency"
    generate.assert_not_awaited()


@pytest.mark.parametrize("field, code", MARKS)
async def test_a_case_marked_while_its_title_is_written_answers_the_mark(
    gated, monkeypatch, field, code
):
    await gated.seed(_TITLE)
    case = await gated.repository.get(CASE_ID)
    case.inquiry.proposed_problem_statement = "Checkout answers 503 since a deploy"

    async def generated(*args, **kwargs):
        setattr(case, field, datetime.now(timezone.utc))
        gated.before = await gated.stored()
        return "Checkout 503s after a deploy", "llm"

    monkeypatch.setattr(title_generation, "_generate_title_with_llm", generated)
    gated.app.state.sanitizer = regex_only_sanitizer()

    assert _refusal(await gated.ask(*_TITLE)) == (409, code)
    assert await gated.stored() == gated.before


@pytest.mark.parametrize("route", [*CONTENT_WRITES, _TITLE], ids=" ".join)
async def test_a_write_publishes_the_503_codes_it_answers(gated, monkeypatch, route):
    """The database fails at each call of the store the route makes, one request
    per call, then the token revocation store does."""
    from faultmaven.main import app

    async def generated(*args, **kwargs):
        return "Checkout 503s after a deploy", "llm"

    monkeypatch.setattr(title_generation, "_generate_title_with_llm", generated)
    gated.app.state.sanitizer = regex_only_sanitizer()
    calls = []

    def failing(real):
        async def call(*args, **kwargs):
            calls.append(real.__name__)
            if len(calls) == fails_at:
                raise DatabaseUnavailable("no connection")
            return await real(*args, **kwargs)

        return call

    answered = {(CASE_ARCHIVE_IN_PROGRESS, True)}
    for fails_at in count(1):
        await gated.seed(route)
        case = await gated.repository.get(CASE_ID)
        case.inquiry.proposed_problem_statement = "Checkout answers 503 since a deploy"
        calls.clear()
        with monkeypatch.context() as patched:
            for name, real in getmembers(gated.repository, iscoroutinefunction):
                if not name.startswith("_"):
                    patched.setattr(gated.repository, name, failing(real))
            answer = await gated.ask(*route)
        if len(calls) < fails_at:
            break
        if answer.status_code == 503:
            answered.add((_refusal(answer)[1], "Retry-After" in answer.headers))
    assert fails_at > 3 and answer.status_code < 300, answer.text

    del gated.app.dependency_overrides[get_current_user_optional]
    del gated.app.dependency_overrides[require_authentication]
    gated.app.state.auth_service = AsyncMock()
    verify = gated.app.state.auth_service.verify_token_with_revocation_check
    verify.side_effect = RevocationStateUnknownError("not read")
    answer = await gated.ask(*route, {"Authorization": f"Bearer {OWNER}"})
    assert answer.status_code == 503
    answered.add((_refusal(answer)[1], "Retry-After" in answer.headers))

    said = app.openapi()["paths"][f"/api/v1{route[1]}"][route[0].lower()]
    said = said["responses"]["503"]
    codes = said["headers"]["x-error-code"]["schema"]["enum"]
    assert sorted(codes) == sorted(code for code, _ in answered)
    for code, timed in answered:
        assert f"`{code}`" in said["description"]
        assert (f"`{code}`, with no `Retry-After`" in said["description"]) is not timed
    assert "A 503 with no `x-error-code`" in said["description"]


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


async def test_the_same_write_sent_again_after_archiving_is_not_held_off(gated):
    """Sent with what the deduplication and idempotency middleware act on. The
    control: once a write is answered 2xx, each of them answers its repeat."""
    gated.app.add_middleware(IdempotencyMiddleware, redis_client=gated.redis)
    gated.app.add_middleware(
        DeduplicationMiddleware,
        settings=get_production_protection_settings(),
        redis_client=gated.redis,
    )
    for route in CONTENT_WRITES:
        keyed = {"Idempotency-Key": str(uuid4()), "Authorization": f"Bearer {OWNER}"}
        in_session = {**keyed, "X-Session-ID": "session-1"}
        held = await gated.gate.begin_archiving(GATE)
        for _ in range(2):
            answer = await gated.write(route, in_session)
            assert _said(answer) == ANSWERS["begin_archiving"], route
        await held.end(deleted=False)
        ran = await gated.write(route, in_session)
        assert ran.status_code < 300, route

        repeat = await gated.ask(*route, in_session)
        assert _refusal(repeat) == (409, DUPLICATE_REQUEST), route
        if route[0] == "POST":  # the only method a key is read on
            replay = await gated.ask(*route, keyed)
            assert replay.headers[IDEMPOTENCY_REPLAYED_HEADER] == "true", route
            assert replay.content == ran.content


@pytest.fixture
async def turn(turn_world):  # noqa: F811
    """A turn on a stored case. ``send()`` sends it under its key;
    ``mark(field)`` marks the case outside it."""
    case = _investigating_case()
    await turn_world.seed(case)

    async def send(**kwargs):
        return await turn_world.client.post(
            f"/api/v1/cases/{case.case_id}/turns",
            data=QUERY,
            headers={"Idempotency-Key": KEY},
            **kwargs,
        )

    async def mark(field):
        now = datetime.now(timezone.utc).isoformat()
        async with turn_world.sessions() as session:
            await session.execute(text(f"UPDATE cases SET {field} = '{now}'"))
            await session.commit()

    async def stored():  # a load fills in the time the statement was confirmed
        return (await turn_world.committed()).model_dump(exclude={"inquiry"})

    key = (TURN_ENTERPRISE, case.case_id)
    return SimpleNamespace(
        world=turn_world, send=send, mark=mark, stored=stored, key=key
    )


async def test_a_keyed_turn_held_off_by_archiving_runs_once_when_sent_again(turn):
    """No middleware answers a turn's repeat: the route's own claim on the key
    is let go with the refusal, and the receipt answers after the commit."""
    world = turn.world
    before = await turn.stored()
    held = await CaseDeleteGate(world.redis).begin_archiving(turn.key)

    for _ in range(2):
        assert _said(await turn.send()) == ANSWERS["begin_archiving"]
    assert await turn.stored() == before
    assert await world.receipts() == []
    world.reserve.assert_not_awaited()
    world.generate.assert_not_awaited()

    await held.end(deleted=False)
    ran, replayed = await turn.send(), await turn.send()
    assert ran.status_code == replayed.status_code == 200, ran.text
    assert IDEMPOTENCY_REPLAYED_HEADER not in ran.headers
    assert replayed.headers[IDEMPOTENCY_REPLAYED_HEADER] == "true"
    assert ran.json()["agent_response"] == replayed.json()["agent_response"]
    assert len(await world.receipts()) == 1
    world.reserve.assert_awaited_once()
    world.generate.assert_awaited_once()


@pytest.mark.parametrize(
    "code", [CASE_ARCHIVED, CASE_DELETE_IN_PROGRESS, CASE_TERMINAL]
)
async def test_a_turn_works_on_the_case_as_it_is_under_the_lease(
    turn, monkeypatch, code
):
    """Marked, or closed, between the turn's first read of the case and its
    lease: refused with that state's own 409, and the file is not taken."""
    world, real = turn.world, dependencies.hold_case

    async def hold_case(redis, key):
        if code == CASE_TERMINAL:
            case = await world.committed()
            execute_user_closure(case, OWNER)
            await world.seed(case)
        else:
            await turn.mark(next(field for field, c in MARKS if c == code))
        turn.before = await turn.stored()
        return await real(redis, key)

    monkeypatch.setattr(dependencies, "hold_case", hold_case)

    answer = await turn.send(files={"files": ("app.log", b"ERROR 503\n", "text/plain")})

    assert _refusal(answer) == (409, code)
    assert await turn.stored() == turn.before
    world.reserve.assert_not_awaited()
    world.generate.assert_not_awaited()
    world.preprocessing.classify_and_extract.assert_not_awaited()
