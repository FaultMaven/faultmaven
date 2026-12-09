"""No reader takes a coverage end more than five minutes after its data was
recorded (#3326, ruling R1.3 and Amendment 2).

A coverage end later than the instant its data was recorded (a file's
``uploaded_at``; a row's source file's, else the row's own ``collected_at``) is
not an observation: data cannot be observed after it was recorded. On the stored
uploads, every end ahead of its upload is either a host clock running a few
minutes fast (the largest lead 247 seconds) or a date the content states (a
certificate expiry, eight hours to ninety days ahead). ``dated_by_its_coverage``
and ``RECORDED_CLOCK_ALLOWANCE`` (``coverage_trust``) decide it for every
reader: symptom currency, the prompt's ``observed_through``, the Tier A time
window rerank, and the relief row's choice and span.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from faultmaven.core.investigation.cause_assurance import reading_order
from faultmaven.core.investigation.coverage_trust import (
    RECORDED_CLOCK_ALLOWANCE,
    dated_by_its_coverage,
)
from faultmaven.core.investigation.prompts.context_builder.evidence import (
    _coverage_overlaps_window,
    _file_observed_attr,
    _observed_attr,
)
from faultmaven.core.investigation.symptom_currency import (
    SymptomCurrency,
    assess_symptom_currency,
    newest_symptom_observation,
)
from faultmaven.modules.case.contracts import (
    CaseSeverity,
    Evidence,
    EvidenceCategory,
    EvidenceSourceType,
    ProblemStatus,
    ProblemVerification,
    UploadedFile,
)
from tests.case_builders import investigating_case

pytestmark = pytest.mark.unit

#: When every row below was recorded, and the instant currency is read at.
RECORDED = datetime(2026, 12, 6, 17, 54, 17, tzinfo=timezone.utc)
#: The clock-ahead host the stored uploads hold: chrony lines 247 s fast.
FAST_HOST = timedelta(seconds=247)
_SECOND = timedelta(seconds=1)


def _row(end, *, source="iso8601", recorded=RECORDED, category=None) -> Evidence:
    return Evidence(
        summary="s",
        category=category or EvidenceCategory.SYMPTOM_EVIDENCE,
        source_type=EvidenceSourceType.LOGS,
        source_file_id="file_0123456789ab",
        primary_purpose="p",
        collected_by="u",
        collected_at_turn=1,
        collected_at=recorded,
        coverage_start_ts=end,
        coverage_end_ts=end,
        coverage_source=source,
    )


def _case(*rows, files=()):
    return investigating_case(
        case_id="case_000000000001",
        current_turn=5,
        statement="checkout 500s",
        problem_verification=ProblemVerification(
            symptom_statement="checkout 500s", severity=CaseSeverity.HIGH
        ),
        problem_status=ProblemStatus.VERIFIED,
        evidence=list(rows),
        uploaded_files=list(files),
    )


def _file(end, *, uploaded=RECORDED, source="iso8601") -> UploadedFile:
    f = UploadedFile(
        file_id="file_0123456789ab",
        filename="cert-check.txt",
        size_bytes=10,
        uploaded_at_turn=3,
        uploaded_at=uploaded,
    )
    f.coverage_start_ts = f.coverage_end_ts = end
    f.coverage_source = source
    return f


# -- symptom currency -----------------------------------------------------------
@pytest.mark.parametrize(
    "lead, currency",
    [
        (FAST_HOST, SymptomCurrency.CURRENT),
        (RECORDED_CLOCK_ALLOWANCE, SymptomCurrency.CURRENT),
        (RECORDED_CLOCK_ALLOWANCE + _SECOND, SymptomCurrency.UNDATED),
        (timedelta(days=90), SymptomCurrency.UNDATED),
    ],
    ids=["clock-ahead-host", "at-allowance", "one-second-past", "stated-expiry"],
)
def test_a_symptom_end_past_the_allowance_dates_nothing(lead, currency):
    """The only symptom row, vouched, ends ``lead`` after it was recorded. Inside
    the allowance the end reads as itself, not clamped; past it the row carries
    no observation time, so a stated date ahead cannot read CURRENT."""
    case = _case(_row(RECORDED + lead))
    assert assess_symptom_currency(case, now=RECORDED) is currency
    expected = RECORDED + lead if currency is SymptomCurrency.CURRENT else None
    assert newest_symptom_observation(case) == expected


def test_a_stated_date_ahead_does_not_outrank_a_past_observation():
    """One row ends eight hours after it was recorded (a stated date), one an
    hour before: the past one is the newest observation, and it is STALE."""
    case = _case(
        _row(RECORDED + timedelta(hours=8)), _row(RECORDED - timedelta(hours=1))
    )
    assert newest_symptom_observation(case) == RECORDED - timedelta(hours=1)
    assert assess_symptom_currency(case, now=RECORDED) is SymptomCurrency.STALE


def test_a_caller_declared_end_past_the_allowance_is_not_counted():
    """The forwarding caller's own instant is held to the same bound."""
    case = _case(_row(RECORDED + timedelta(hours=1), source="caller_declared"))
    assert newest_symptom_observation(case) is None


def test_a_zone_less_local_end_ahead_of_its_record_is_undated_3341():
    """Decided row, #3341: a live log from a host east of UTC writing local time
    with no zone, read as UTC, ends two hours ahead of its record. It reads
    UNDATED (``main`` read CURRENT). #3341's fix, applying the host's offset,
    moves this row."""
    naive = (RECORDED + timedelta(hours=2)).replace(tzinfo=None)
    case = _case(_row(naive))
    assert assess_symptom_currency(case, now=RECORDED) is SymptomCurrency.UNDATED


def test_a_row_is_bounded_by_its_source_file_upload_not_its_own_record():
    """F1: the file was uploaded at ``RECORDED`` with a stated end eight hours
    later; a row minted from it after that instant still cannot date the
    symptom, because its data was recorded at the upload. A row whose file
    does not resolve on the case falls back to its own ``collected_at``."""
    stated = RECORDED + timedelta(hours=8)
    row = _row(stated, recorded=RECORDED + timedelta(hours=9))
    now = stated
    case = _case(row, files=[_file(stated)])
    assert assess_symptom_currency(case, now=now) is SymptomCurrency.UNDATED
    assert _observed_attr(row, case) == ""

    unresolved = _case(row)
    assert newest_symptom_observation(unresolved) == stated
    assert assess_symptom_currency(unresolved, now=now) is SymptomCurrency.CURRENT


# -- the prompt's observed_through ----------------------------------------------
def test_an_end_past_the_allowance_is_not_rendered():
    """For a row (``collected_at``) and for a file (``uploaded_at``)."""
    past = RECORDED + RECORDED_CLOCK_ALLOWANCE + _SECOND
    assert _observed_attr(_row(past)) == ""
    assert _observed_attr(_file(past)) == ""
    assert _file_observed_attr(_file(past)) == ""


def test_an_end_inside_the_allowance_ahead_of_the_clock_renders_with_no_age():
    recorded = datetime.now(timezone.utc)
    end = recorded + timedelta(minutes=4)
    assert _observed_attr(_row(end, recorded=recorded)) == (
        f' observed_through="{end.isoformat()}"'
    )


@pytest.mark.parametrize(
    "source, basis",
    [("iso8601", ""), ("syslog_bsd_noyear", ' observed_basis="inferred_year"')],
)
def test_an_end_at_or_before_its_record_renders_as_before(source, basis):
    recorded = datetime.now(timezone.utc)
    end = recorded - timedelta(hours=2)
    expected = f' observed_through="{end.isoformat()}" age="2h"{basis}'
    assert _observed_attr(_row(end, source=source, recorded=recorded)) == expected
    assert _observed_attr(_file(end, uploaded=recorded, source=source)) == expected
    at = _observed_attr(_row(recorded, source=source, recorded=recorded))
    assert at == f' observed_through="{recorded.isoformat()}" age="0m"{basis}'


# -- the relief row ---------------------------------------------------------------
@pytest.mark.parametrize(
    "lead, dated",
    [
        (FAST_HOST, True),
        (RECORDED_CLOCK_ALLOWANCE, True),
        (RECORDED_CLOCK_ALLOWANCE + _SECOND, False),
    ],
)
def test_a_relief_row_is_dated_by_its_coverage_only_inside_the_allowance(lead, dated):
    row = SimpleNamespace(
        evidence_id="ev_000000000001",
        coverage_end_ts=RECORDED + lead,
        coverage_source="iso8601",
        collected_at=RECORDED,
    )
    assert reading_order(row, None)[0] is dated
    assert dated_by_its_coverage(row) is dated


# -- the Tier A time-window rerank (F3) -------------------------------------------
@pytest.mark.parametrize(
    "lead, promoted", [(FAST_HOST, True), (RECORDED_CLOCK_ALLOWANCE + _SECOND, False)]
)
def test_the_window_rerank_reads_only_an_end_inside_the_allowance(lead, promoted):
    """A row whose span covers the user's window takes the promotion only when
    its end dates its data; ``trusted=may_be_stated``, as the prompt."""
    row = _row(RECORDED + lead)
    naive = RECORDED.replace(tzinfo=None)  # a window parsed from the user's text
    window = (naive - timedelta(hours=1), naive + timedelta(days=1))
    assert _coverage_overlaps_window(row, window, _case(row)) is promoted
