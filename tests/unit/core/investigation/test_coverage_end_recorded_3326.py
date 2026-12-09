"""No reader takes a coverage end more than five minutes after its row was
recorded (#3326, ruling R1.3).

A coverage end later than the instant its row or file was recorded is not an
observation: data cannot be observed after it was recorded. On the stored
uploads, every end ahead of its upload is either a host clock running a few
minutes fast (the largest lead 247 seconds) or a date the content states (a
certificate expiry, eight hours to ninety days ahead). ``dated_by_its_coverage``
and ``RECORDED_CLOCK_ALLOWANCE`` (``coverage_trust``) decide it for every
reader: symptom currency, the prompt's ``observed_through``, and the relief
row's choice and span.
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


def _case(*rows):
    return investigating_case(
        case_id="case_000000000001",
        current_turn=5,
        statement="checkout 500s",
        problem_verification=ProblemVerification(
            symptom_statement="checkout 500s", severity=CaseSeverity.HIGH
        ),
        problem_status=ProblemStatus.VERIFIED,
        evidence=list(rows),
    )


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


# -- the prompt's observed_through ----------------------------------------------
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
    assert reading_order(row)[0] is dated
    assert (
        dated_by_its_coverage(row.coverage_end_ts, row.coverage_source, RECORDED)
        is dated
    )
