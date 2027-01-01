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

from faultmaven.core.investigation.cause_assurance import (
    mitigation_observation,
    reading_order,
)
from faultmaven.core.investigation.coverage_trust import (
    RECORDED_CLOCK_ALLOWANCE,
    dated_by_its_coverage,
)
from faultmaven.core.investigation.outcome import compute_case_outcome
from faultmaven.core.investigation.prompts.context_builder import evidence
from faultmaven.core.investigation.prompts.context_builder.evidence import (
    _build_evidence_context,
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
    WritePoint,
)
from tests.case_builders import investigating_case
from tests.unit.core.investigation.bound_rows import (
    bound_row,
    ensure_subjects,
    mitigated,
)
from tests.unit.core.investigation.given_tools import DEFAULT_GIVEN
from tests.unit.core.investigation.test_timeline_rerank import _patch_flag

pytestmark = pytest.mark.unit

_PRESENT = EvidenceCategory.SYMPTOM_EVIDENCE
_GONE = EvidenceCategory.SYMPTOM_ABSENCE_EVIDENCE

#: When every row below was recorded, and the instant currency is read at.
RECORDED = datetime(2026, 12, 6, 17, 54, 17, tzinfo=timezone.utc)
#: The clock-ahead host the stored uploads hold: chrony lines 247 s fast.
FAST_HOST = timedelta(seconds=247)
_SECOND = timedelta(seconds=1)


def _row(end, *, source="iso8601_zoned", recorded=RECORDED, category=None) -> Evidence:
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


def _file(end, *, uploaded=RECORDED, source="iso8601_zoned") -> UploadedFile:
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
    end = RECORDED + lead
    expected = (end, False, end) if currency is SymptomCurrency.CURRENT else None
    assert newest_symptom_observation(case) == expected


def test_a_stated_date_ahead_does_not_outrank_a_past_observation():
    """One row ends eight hours after it was recorded (a stated date), one an
    hour before: the past one is the newest observation, and it is STALE."""
    case = _case(
        _row(RECORDED + timedelta(hours=8)), _row(RECORDED - timedelta(hours=1))
    )
    end = RECORDED - timedelta(hours=1)
    assert newest_symptom_observation(case) == (end, False, end)
    assert assess_symptom_currency(case, now=RECORDED) is SymptomCurrency.STALE


def test_a_caller_declared_end_past_the_allowance_is_not_counted():
    """The forwarding caller's own instant is held to the same bound."""
    case = _case(_row(RECORDED + timedelta(hours=1), source="caller_declared"))
    assert newest_symptom_observation(case) is None


def test_a_zone_less_local_end_ahead_of_its_record_is_undated_3341():
    """Decided row, #3341: a live log from a host east of UTC writing local time
    with no zone ends, by its wall clock, two hours ahead of its record. It
    reads UNDATED (``main`` read CURRENT): no offset is inferred, and the bound
    is the same for a local end, so it stays no observation time."""
    naive = (RECORDED + timedelta(hours=2)).replace(tzinfo=None)
    case = _case(_row(naive, source="iso8601"))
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
    assert newest_symptom_observation(unresolved) == (stated, False, stated)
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
    [
        ("iso8601_zoned", ""),
        ("syslog_bsd_noyear_zoned", ' observed_basis="inferred_year"'),
    ],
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
        coverage_source="iso8601_zoned",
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


# -- F1 through the real readers ----------------------------------------------------
#: When the rows below were minted: after the stated end the F1 file carries.
MINTED = RECORDED + timedelta(hours=9)
STATED = RECORDED + timedelta(hours=8)


def _minted(case, category, turn, *, uploaded, end):
    """A row minted at ``MINTED`` from its own file, uploaded at ``uploaded``,
    covering the ten minutes to ``end``. The F1 row is ``uploaded=RECORDED,
    end=STATED``: dated by its own ``collected_at`` it would read, dated by
    its data's upload it does not. The control is uploaded at ``MINTED``."""
    row = bound_row(
        case,
        category,
        turn=turn,
        collected_at=MINTED,
        coverage_start_ts=end - timedelta(minutes=10),
        coverage_end_ts=end,
        coverage_source="iso8601_zoned",
    )
    case.find_uploaded_file(row.source_file_id).uploaded_at = uploaded
    return row


def _open_tag(rendered: str, row) -> str:
    start = rendered.index(f'id="{row.evidence_id}"')
    return rendered[start : rendered.index(">", start)]


@pytest.mark.parametrize("recent", [None, 0], ids=["tier-a", "tier-b"])
def test_the_evidence_render_bounds_a_row_by_its_files_upload(recent, monkeypatch):
    """The prompt's evidence block, in Tier A and in Tier B: the F1 row carries
    no ``observed_through``; the control row, uploaded after its data, does."""
    if recent is not None:
        monkeypatch.setattr(evidence, "EVIDENCE_CONTEXT_RECENT_COUNT", recent)
    case = investigating_case(current_turn=10)
    f1 = _minted(case, _PRESENT, 9, uploaded=RECORDED, end=STATED)
    control = _minted(case, _PRESENT, 9, uploaded=MINTED, end=RECORDED)
    rendered = _build_evidence_context(case)
    assert "observed_through=" not in _open_tag(rendered, f1)
    assert "observed_through=" in _open_tag(rendered, control)


def test_the_relief_row_and_its_span_are_bounded_by_the_files_upload():
    """``mitigation_observation``: of two relief rows at turn 7 the F1 row's
    later end does not make it the relief row; alone, it is the relief row and
    its span is not stated."""
    case = investigating_case()
    mitigated(case, attempt=6)
    _minted(case, _GONE, 7, uploaded=RECORDED, end=STATED)
    control = _minted(case, _GONE, 7, uploaded=MINTED, end=RECORDED)
    seen = mitigation_observation(case)
    assert (seen.relief_row_id, seen.span) == (
        control.evidence_id,
        timedelta(minutes=10),
    )

    case = investigating_case()
    mitigated(case, attempt=6)
    f1 = _minted(case, _GONE, 7, uploaded=RECORDED, end=STATED)
    seen = mitigation_observation(case)
    assert (seen.relief_row_id, seen.span) == (f1.evidence_id, None)


def test_the_present_row_is_not_chosen_by_an_end_past_its_files_upload():
    """outcome's last observation: of two present rows in one turn, the F1
    row's later end does not win."""
    case = investigating_case()
    ensure_subjects(case, turn=1)
    _minted(case, _PRESENT, 9, uploaded=RECORDED, end=STATED)
    control = _minted(case, _PRESENT, 9, uploaded=MINTED, end=RECORDED)
    problem = compute_case_outcome(None, case, at=WritePoint.BACKFILL).problem
    assert (problem.last_observed_turn, problem.last_observed_present_row_id) == (
        9,
        control.evidence_id,
    )


def test_the_window_rerank_promotes_no_row_by_an_end_past_its_files_upload(
    monkeypatch,
):
    """F3 through ``_build_evidence_context`` with the rerank on and a fixed
    ISO window: the F1 row and the control both cover it, but only the control
    takes the Tier A promotion; two log rows outside the window hold the rest
    of Tier A. Fixed instants throughout, so it holds at any time of day."""
    monkeypatch.setattr(evidence, "EVIDENCE_CONTEXT_RECENT_COUNT", 2)
    query = "errors from 2026-12-06T17:00 to 2026-12-07T04:00"
    window = (datetime(2026, 12, 6, 17, 0), datetime(2026, 12, 7, 4, 0))
    assert evidence._extract_time_window_from_query(query) == window, "premise"
    case = investigating_case(current_turn=10)

    def row(end, uploaded, source_type):
        made = bound_row(
            case,
            _PRESENT,
            turn=9,
            source_type=source_type,
            collected_at=MINTED,
            coverage_start_ts=end - timedelta(minutes=10),
            coverage_end_ts=end,
            coverage_source="iso8601_zoned",
        )
        file = case.find_uploaded_file(made.source_file_id)
        file.uploaded_at, file.structural_index = uploaded, "index " * 20
        return made

    config = EvidenceSourceType.CONFIGURATION
    f1 = row(STATED, RECORDED, config)
    control = row(RECORDED, MINTED, config)
    for _ in range(2):
        row(RECORDED - timedelta(days=1), MINTED, EvidenceSourceType.LOGS)
    with _patch_flag(True):
        rendered = _build_evidence_context(
            case,
            user_query=query,
            processing_mode="directed_analysis",
            given_tools=DEFAULT_GIVEN,
        )

    def promoted(made) -> bool:
        start = rendered.index(f'id="{made.evidence_id}"')
        return "<file_extract" in rendered[start : rendered.index("</evidence", start)]

    assert (promoted(f1), promoted(control)) == (False, True)
