"""The date a finished case can be archived, and when it is shown (#3576)."""

import time
from datetime import date, datetime, timedelta, timezone

import pytest

from faultmaven.modules.case.contracts import CaseState, ClosureReason
from faultmaven.modules.case.domain.models.archiving import (
    archive_due_at,
    archive_notice,
)
from tests.case_builders import make_case

pytestmark = [pytest.mark.unit]

UTC = timezone.utc
OPENED = datetime(2026, 1, 1, tzinfo=UTC)
ENDED = datetime(2026, 1, 10, 8, 30, tzinfo=UTC)
DUE = datetime(2026, 4, 10, 8, 30, tzinfo=UTC)  # 90 days later
LONG_OPEN = date(2025, 1, 1)
DAY = timedelta(days=1)


@pytest.fixture(autouse=True)
def _a_server_far_from_utc(monkeypatch):
    """So that a time without a zone, read as the server's own, is another one."""
    with monkeypatch.context() as patched:
        patched.setenv("TZ", "Asia/Tokyo")
        time.tzset()
        yield
    time.tzset()


def _message(at, role="user"):
    return {"role": role, "content": "x", "created_at": at, "turn_number": 1}


def _case(*messages, **fields):
    fields.setdefault("closed_at", ENDED)
    return make_case(
        **{
            "state": CaseState.CLOSED,
            "closure_reason": ClosureReason.INQUIRY_ONLY,
            "created_at": OPENED,
            "messages": list(messages),
            **fields,
        }
    )


def _shown(case, now=DUE, start=LONG_OPEN):
    return archive_notice(case, start=start, now=now)


def test_the_date_shows_from_exactly_14_days_before_and_stays_when_overdue():
    case = _case()
    assert _shown(case, DUE - 14 * DAY - timedelta(microseconds=1)) is None
    for now in (DUE - 14 * DAY, DUE, DUE + 30 * DAY):  # the last: the job is late
        assert _shown(case, now) == DUE


@pytest.mark.parametrize("latest", ["ended_at", "last_user_turn_at", "undone_at"])
def test_the_90_days_run_from_the_latest_of_the_three(latest):
    times = dict.fromkeys(("ended_at", "last_user_turn_at", "undone_at"), ENDED)
    times[latest] = ENDED + 5 * DAY
    assert archive_due_at(**times, start=LONG_OPEN) == DUE + 5 * DAY


def test_a_question_on_a_finished_case_moves_the_date_and_no_other_row_does():
    asked = "2026-02-01T00:00:00+00:00"
    later = "2026-03-01T00:00:00+00:00"
    case = _case(
        _message(asked), *(_message(later, r) for r in ("assistant", "system"))
    )
    assert _shown(case, now=DUE + 30 * DAY) == datetime(2026, 5, 2, tzinfo=UTC)


@pytest.mark.parametrize("zone", [UTC, None], ids=["utc", "no zone"])
def test_an_undo_moves_the_date(zone):
    undone = (ENDED + DAY).replace(tzinfo=zone)
    assert _shown(_case(archive_undone_at=undone)) == DUE + DAY


@pytest.mark.parametrize(
    "spelled",
    [
        "2026-02-01T12:00:00.600000",  # SQLite, with no zone
        "2026-02-01 12:00:00.600000",
        "2026-02-01T12:00:00.6+00:00",  # PostgreSQL's JSON
        "2026-02-01T14:00:00.6+02:00",
        "2026-02-01T12:00:00.6Z",
    ],
)
def test_every_spelling_of_a_turns_time_is_the_same_instant(spelled):
    due = _shown(_case(_message(spelled)), now=DUE + 30 * DAY)
    assert due.isoformat() == "2026-05-02T12:00:00.600000+00:00"


def test_the_last_turn_is_the_latest_in_time_not_in_text():
    first, last = "2026-02-02T01:00:00+00:00", "2026-02-01T23:30:00-05:00"
    due = _shown(_case(_message(last), _message(first)), now=DUE + 30 * DAY)
    assert due == datetime(2026, 5, 3, 4, 30, tzinfo=UTC)


def test_an_overdue_case_shows_the_start_date_from_the_day_it_is_set():
    start = date(2027, 3, 1)
    opens = datetime(2027, 3, 1, tzinfo=UTC)
    assert _shown(_case(), opens - 14 * DAY, start) == opens
    assert _shown(_case(), opens - 15 * DAY, start) is None


def test_no_start_date_shows_nothing():
    assert _shown(_case(), start=None) is None


@pytest.mark.parametrize(
    "case",
    [
        make_case(created_at=OPENED),
        _case(archived_at=DUE),
        _case(deleting_since=DUE),
    ],
    ids=["open", "archived", "being deleted"],
)
def test_a_case_that_the_job_will_not_archive_shows_nothing(case):
    assert _shown(case) is None
