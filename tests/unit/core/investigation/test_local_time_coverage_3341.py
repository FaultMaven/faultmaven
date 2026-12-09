"""A zone-less coverage end is a local time no reader dates (#3341).

A plain stamp name is the host's wall clock in a zone nothing on the row
states: its instant lies anywhere from ``end - 14 h`` to ``end + 12 h``, and
never after its data was recorded. No reader states its own offset, an age
or a CURRENT reading from it; the STALE note states only an upper-bound
instant, in UTC. None classifies on it except where the conclusion holds
under every offset. A ``_zoned`` name is an instant, read as before.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from faultmaven.core.investigation.cause_assurance import _relief_span, reading_order
from faultmaven.core.investigation.coverage_trust import (
    INFERRED_COVERAGE_SOURCES,
    LOCAL_COVERAGE_SOURCES,
    RECORDED_CLOCK_ALLOWANCE,
    VOUCHED_COVERAGE_SOURCES,
    ZONED_COVERAGE_SOURCES,
)
from faultmaven.core.investigation.milestone_engine.milestone_inference import (
    _evidence_coverage,
)
from faultmaven.core.investigation.prompts.context_builder.evidence import (
    _observed_attr,
    _symptom_currency_note,
)
from faultmaven.core.investigation.prompts.templates.blocks import (
    _OBSERVATION_TIME_BLOCK,
)
from faultmaven.core.investigation.symptom_currency import (
    SymptomCurrency,
    assess_symptom_currency,
)
from faultmaven.modules.case.contracts import UploadedFile
from faultmaven.modules.preprocessing.extractors.utils import (
    _TS_PATTERNS,
    _extract_timestamp_with_source,
    extract_time_range_ts,
)
from tests.unit.core.investigation.test_coverage_end_recorded_3326 import (
    RECORDED,
    _case,
)
from tests.unit.core.investigation.test_coverage_end_recorded_3326 import _row as _a_row

pytestmark = pytest.mark.unit

_H = timedelta(hours=1)


def _row(end, *, source="iso8601", **kwargs):
    """A symptom row, local unless ``source`` says otherwise."""
    return _a_row(end, source=source, **kwargs)


_M = timedelta(minutes=1)


def _currency(*rows, now=RECORDED):
    return assess_symptom_currency(_case(*rows), now=now)


# -- symptom currency ---------------------------------------------------------------
def test_a_local_end_three_hours_old_is_undated_not_stale():
    """7b0a08862 read it STALE: a host west of UTC by three hours or more was
    observing now."""
    assert _currency(_row(RECORDED - 3 * _H)) is SymptomCurrency.UNDATED


@pytest.mark.parametrize(
    "after, currency",
    [(36 * _M, SymptomCurrency.STALE), (34 * _M, SymptomCurrency.UNDATED)],
)
def test_a_local_end_is_stale_once_its_record_is(after, currency):
    """Its true instant is never after its data was recorded (plus the
    allowance), so it is stale once the record is, whatever the zone."""
    assert _currency(_row(RECORDED - 3 * _H), now=RECORDED + after) is currency


def test_a_local_end_thirteen_hours_old_is_stale():
    assert _currency(_row(RECORDED - 13 * _H)) is SymptomCurrency.STALE


def test_a_zoned_current_row_beside_a_local_row_is_current():
    rows = _row(RECORDED - 10 * _M, source="iso8601_zoned"), _row(RECORDED - 3 * _H)
    assert _currency(*rows) is SymptomCurrency.CURRENT


def test_a_zoned_stale_row_beside_a_local_row_recorded_now_is_undated():
    rows = _row(RECORDED - 3 * _H, source="iso8601_zoned"), _row(RECORDED - 3 * _H)
    assert _currency(*rows) is SymptomCurrency.UNDATED


@pytest.mark.parametrize(
    "age, currency",
    [(10 * _M, SymptomCurrency.CURRENT), (3 * _H, SymptomCurrency.STALE)],
)
@pytest.mark.parametrize("source", ["iso8601_t_zoned", "syslog_bsd_zoned", "epoch_s"])
def test_a_zoned_end_reads_as_before(source, age, currency):
    assert _currency(_row(RECORDED - age, source=source)) is currency


def test_a_local_end_ahead_of_its_record_is_undated():
    """East of UTC: two hours ahead, it is no observation time (the bound is not
    widened for a local end)."""
    row = _row(RECORDED + 2 * _H)
    assert _currency(row) is SymptomCurrency.UNDATED
    assert _observed_attr(row) == ""


# -- the currency note ---------------------------------------------------------------
def _note(end, *, source="iso8601"):
    """The note on a case whose one symptom row ends at ``end``, recorded now."""
    now = datetime.now(timezone.utc)
    return _symptom_currency_note(
        _case(_row(now - end, source=source, recorded=now)), "symptom_verified"
    )


def test_an_undated_note_keeps_the_local_wall_clock():
    note, wall = _note(3 * _H), "by the host's own clock, zone unknown"
    assert "is UNKNOWN" in note and wall in note
    assert "+00:00" not in note


_THROUGH = (
    ". Symptom requests cover the first occurrence through that instant, the "
    "investigation window for symptoms, "
)


def _stale_local(note, bound, end):
    """The STALE note for a local row: the window-end instant, then its stamp."""
    wall = end.replace(tzinfo=None).isoformat()
    assert note.startswith(
        f" — symptom last observed no later than {bound.isoformat()} (its stamp "
        f"reads {wall} by the host's own clock, zone unknown){_THROUGH}"
    )
    assert "later of" not in note and note.count("observed") == 1


def test_a_stale_local_note_ends_the_window_at_end_plus_twelve_hours():
    """Recorded now, the row's ``end + 12 h`` is the smaller term."""
    currency, note, now = _mixed_note((13 * _H, "iso8601", 0 * _M))
    assert currency is SymptomCurrency.STALE
    _stale_local(note, now - 13 * _H + 12 * _H, now - 13 * _H)


def test_a_zoned_note_states_the_instant():
    currency, note, now = _mixed_note((3 * _H, "iso8601_zoned", 0 * _M))
    assert currency is SymptomCurrency.STALE
    assert note.startswith(
        f" — symptom last observed {(now - 3 * _H).isoformat()}{_THROUGH}"
    )
    assert "zone unknown" not in note and "no later than" not in note


def _mixed_note(*rows):
    """``(age, source, recorded_ago)`` rows, read now: the reading and its note."""
    now = datetime.now(timezone.utc)
    case = _case(
        *(_row(now - age, source=s, recorded=now - ago) for age, s, ago in rows)
    )
    note = _symptom_currency_note(case, "symptom_verified")
    return assess_symptom_currency(case, now=now), note, now


def test_a_current_note_cites_the_zoned_row_that_decided_it():
    currency, note, now = _mixed_note(
        (10 * _M, "iso8601_zoned", 0 * _M), (3 * _H, "iso8601", 0 * _M)
    )
    assert currency is SymptomCurrency.CURRENT
    assert note == f" — symptom last observed {(now - 10 * _M).isoformat()}"


def test_a_stale_note_ends_the_window_at_the_latest_possible_instant():
    """Review case 2: the local row may have been seen up to its record plus
    the allowance, after the zoned row's end, so the zoned stamp is not cited."""
    currency, note, now = _mixed_note(
        (2 * _H, "iso8601_zoned", _H), (10 * _H, "iso8601", _H)
    )
    assert currency is SymptomCurrency.STALE
    _stale_local(note, now - _H + RECORDED_CLOCK_ALLOWANCE, now - 10 * _H)
    assert (now - 2 * _H).isoformat() not in note


@pytest.mark.parametrize("reverse", [False, True])
def test_a_stale_note_cites_the_local_row_with_the_latest_bound(reverse):
    """The first row's wall clock is later, but its record bounds it at now -
    11 h 55 min; the second may have been seen up to now - 2 h."""
    now = datetime.now(timezone.utc)
    rows = [
        _row(now - 13 * _H, recorded=now - 12 * _H),
        _row(now - 14 * _H, recorded=now - _H),
    ]
    case = _case(*rows[:: -1 if reverse else 1])
    assert assess_symptom_currency(case, now=now) is SymptomCurrency.STALE
    note = _symptom_currency_note(case, "symptom_verified")
    _stale_local(note, now - 2 * _H, now - 14 * _H)


def test_a_zoned_row_later_than_every_local_bound_reads_as_main():
    currency, note, now = _mixed_note(
        (_H, "iso8601_zoned", 0 * _M), (20 * _H, "iso8601", 19 * _H)
    )
    assert currency is SymptomCurrency.STALE
    assert note.startswith(
        f" — symptom last observed {(now - _H).isoformat()}{_THROUGH}"
    )
    assert "zone unknown" not in note and "no later than" not in note


def _main_stale_note(instant):
    """``main``'s STALE note for a zoned instant, word for word."""
    return (
        f" — symptom last observed {instant.isoformat()}. Symptom requests cover "
        "the first occurrence through that instant, the investigation window for "
        "symptoms, and name absolute timestamps rather than relative windows like "
        "--since=30m; now is a different window; changes are looked for back to "
        "the last known good. Do not read a clean current-state reading as "
        "counter-evidence: it looks at a period the symptom was never claimed "
        "to be in. A present reading that shows the same failure, in submitted "
        "data, is a new symptom observation. A present reading is never a "
        "precondition for cause work"
    )


@pytest.mark.parametrize(
    "rows",
    [
        [(3 * _H, "iso8601_zoned", 0 * _M)],
        [(_H, "iso8601_zoned", 0 * _M), (20 * _H, "iso8601", 19 * _H)],
    ],
    ids=["zoned only", "zoned bounds a local row"],
)
def test_a_zoned_stale_note_is_mains_text_for_its_instant(rows):
    """The re-entry ruling, R1.2: the whole note, not a prefix."""
    currency, note, now = _mixed_note(*rows)
    assert currency is SymptomCurrency.STALE
    assert note == _main_stale_note(now - rows[0][0])


@pytest.mark.parametrize("reverse", [False, True])
def test_a_tie_on_the_bound_goes_to_the_later_end(reverse):
    """Two local rows recorded together share an upper bound, their record."""
    now = datetime.now(timezone.utc)
    rows = [_row(now - age, recorded=now) for age in (_H, 2 * _H)]
    note = _symptom_currency_note(
        _case(*rows[:: -1 if reverse else 1]), "symptom_verified"
    )
    wall = (now - _H).replace(tzinfo=None).isoformat()
    assert "is UNKNOWN" in note and f"Its latest stamp reads {wall} by" in note


# -- observed_through ---------------------------------------------------------------
@pytest.mark.parametrize(
    "source, basis",
    [("iso8601", "local_time"), ("syslog_bsd_noyear", "local_time inferred_year")],
)
def test_a_local_end_renders_its_wall_clock_with_no_age(source, basis):
    end = RECORDED - 2 * _H
    attr = _observed_attr(_row(end, source=source))
    assert attr == (
        f' observed_through="{end.replace(tzinfo=None).isoformat()}"'
        f' observed_basis="{basis}"'
    )


def test_a_zoned_end_renders_its_instant_and_age():
    recorded = datetime.now(timezone.utc)
    end = recorded - 2 * _H
    row = _row(end, source="iso8601_zoned", recorded=recorded)
    assert _observed_attr(row) == f' observed_through="{end.isoformat()}" age="2h"'


# -- relief span and reading order ----------------------------------------------------
def _relief(source, *, start=RECORDED - 20 * _M, end=RECORDED - 5 * _M):
    return SimpleNamespace(
        evidence_id="ev_000000000001",
        coverage_start_ts=start,
        coverage_end_ts=end,
        coverage_source=source,
        collected_at=RECORDED,
    )


@pytest.mark.parametrize(
    "source, span",
    [
        ("iso8601", 15 * _M),
        ("iso8601_zoned", 15 * _M),
        ("syslog_bsd_noyear", None),
        ("syslog_bsd_noyear_zoned", None),
    ],
)
def test_a_relief_span_needs_a_stated_year_in_either_zone_class(source, span):
    assert _relief_span(_relief(source), None) == span


def test_a_local_relief_span_ahead_of_its_record_is_none():
    row = _relief("iso8601", start=RECORDED + _H, end=RECORDED + 2 * _H)
    assert _relief_span(row, None) is None


def test_a_local_end_does_not_outrank_a_later_recorded_row():
    """Only a vouched end orders by coverage; a local row orders by its record."""
    local = _relief("iso8601")
    later = SimpleNamespace(
        evidence_id="ev_000000000002",
        coverage_end_ts=None,
        coverage_source=None,
        collected_at=RECORDED + _H,
    )
    assert max([local, later], key=lambda r: reading_order(r, None)) is later
    zoned = _relief("iso8601_zoned")
    assert max([zoned, later], key=lambda r: reading_order(r, None)) is zoned


# -- a mixed-class extract (the fix ruling on #3347, declined 2) ------------------
_MIXED = "2026-12-06T15:00:00Z collector start\n2026-12-06 17:39:00,123 - app - ERROR x"
_END = datetime(2026, 12, 6, 17, 39, tzinfo=timezone.utc)


def test_a_mixed_class_extract_is_a_row_at_its_end_with_no_span():
    """The row folds ``(None, end)`` to its end: no relief span, and the end
    any reader classifies on is unmoved."""
    assert _evidence_coverage(_case(), None, _MIXED) == (_END, _END, "iso8601")
    row = _relief("iso8601", start=_END, end=_END)
    row.collected_at = _END + _H
    assert _relief_span(row, None) is None


def test_a_mixed_class_file_lends_no_span_to_its_rows():
    """The file stores ``(None, end)``, which no row inherits."""
    start, end, source = extract_time_range_ts(_MIXED, allow_stated_dates=False)
    assert (start, end, source) == (None, _END, "iso8601")
    file = UploadedFile(
        file_id="file_0123456789ab",
        filename="collector.log",
        size_bytes=10,
        uploaded_at_turn=3,
        uploaded_at=_END + _H,
    )
    file.coverage_start_ts, file.coverage_end_ts = start, end
    file.coverage_source = source
    case = _case(files=[file])
    assert _evidence_coverage(case, file.file_id, None) == (None, None, None)


# -- the prompt contract -------------------------------------------------------------
def test_the_prompt_describes_every_basis_it_renders():
    """Each combination ``_observed_attr`` renders, and the do-not-ask rule
    for every ``observed_through`` (``agent-behavioral-rules.md``)."""
    block = " ".join(_OBSERVATION_TIME_BLOCK.split())
    for statement in (
        "observed_through PRESENT, whatever its age or basis. Do NOT list a timestamp",
        "observed_through with an age — the item's time is KNOWN",
        "observed_through with no age, and no observed_basis or only inferred_year"
        " — the time is KNOWN",
        'observed_basis="local_time" — observed_through is the host\'s own clock',
        'observed_basis="local_time inferred_year" — local_time governs recency',
    ):
        assert statement in block


# -- the trust pin ---------------------------------------------------------------------
def test_every_name_the_scan_can_report_has_a_zone_and_a_year_class():
    """Derived from ``_TS_PATTERNS``: each pattern's name, its year-less form
    where its year is optional, and each with ``_zoned`` where it has a zone
    group. Each name is checked against its own grammar, not the sets against
    each other: zoned when it says ``_zoned`` or is an epoch, local otherwise,
    inferred when year-less, vouched when zoned and not year-less."""
    names = set()
    for name, pattern in _TS_PATTERNS:
        bases = {name} | ({f"{name}_noyear"} if "year" in pattern.groupindex else set())
        names |= bases
        if "zone" in pattern.groupindex:
            names |= {f"{base}_zoned" for base in bases}
    read = {  # the scan reports these names: a positive control on the derivation
        _extract_timestamp_with_source(line, allow_stated_dates=False)[1]
        for line in ("2026-12-06T17:54:17Z", "2026-12-06 17:54:17 UTC")
        + ("Dec  6 17:54:17 2026 GMT", "Dec  6 17:54:17 UTC x", "Dec  6 17:54:17 x")
        + ("[06/Dec/2026:17:54:17 -0800] GET", "[06/Dec/2026:17:54:17.123] fe")
    }
    assert read <= names and len(names) == 16
    for name in names:
        zoned = name.endswith("_zoned") or name.startswith("epoch_")
        inferred = "_noyear" in name
        assert (name in ZONED_COVERAGE_SOURCES) is zoned, name
        assert (name in LOCAL_COVERAGE_SOURCES) is (not zoned), name
        assert (name in INFERRED_COVERAGE_SOURCES) is inferred, name
        assert (name in VOUCHED_COVERAGE_SOURCES) is (zoned and not inferred), name
    assert not ZONED_COVERAGE_SOURCES & LOCAL_COVERAGE_SOURCES
    assert "caller_declared" in ZONED_COVERAGE_SOURCES & VOUCHED_COVERAGE_SOURCES
    assert "caller_declared" not in LOCAL_COVERAGE_SOURCES
