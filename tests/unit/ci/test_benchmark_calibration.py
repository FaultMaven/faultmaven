"""The benchmark gate's instrument (#908).

`tests/benchmarks/` is excluded from both CI test suites (`-m "not
benchmark"`) and runs in a workflow of its own, so nothing in the ordinary
suite exercises it. This file does — it is deliberately unmarked so it runs
in `Test Standalone`/`Test Cloud`, where a broken calibration is cheap to
find rather than being discovered by a benchmark job a week later. The one
exception is `TestTheGrowthHelper`, which times real workloads and so is
marked `performance` (#2090).

What it holds down, and why each one:

* **The floor.** `calibration_scale()` never drops below 1.0, so the scale
  cannot tighten a budget. That is the property that makes the reference
  constant safe to be approximately right, and the one that makes the
  instrument's own noise affordable.
* **The correction.** A machine measurably slower than the reference gets a
  proportionally larger budget, which is the one thing #908 asked for.
* **The direction on throughput.** Throughput is 1/latency, so its floor
  must be DIVIDED by the scale. Multiplying would tighten it on exactly the
  runners the correction exists to relieve, and the error is invisible at a
  scale of 1.0 — which is every developer machine.
* **Discrimination.** A uniform slowdown across every test cancels; a
  regression in one path does not. Asserted as the two columns, because a
  scheme that only passes the first has disabled the benchmarks. #1556
  re-anchored the budgets to 2-3x measured cost, so the second column is
  now a GROSS regression and the 30%-detection column asserts that it does
  NOT fire — the trade, pinned rather than left to be rediscovered.
* **The budget table (#1556).** Every anchor in `tests/benchmarks/budgets.py`
  sits 2-3x above the p95 that module records for it, every anchor is the
  stricter of that budget's two numbers, and every entry is used by a test
  that exists. The band is enforced at import time by the dataclasses too;
  here it is visible as a test.
* **Which number is asserted.** A pull request compares the regression
  anchor, scaled; `FM_BENCHMARK_ABSOLUTE` compares the raw product target,
  unscaled. Driven through the helper, because the split being described
  correctly in three docstrings is not the same as it working.
* **Single comparison site.** An AST scan of `tests/benchmarks/` fails if a
  latency or throughput threshold is compared anywhere but the two helpers.
  Before #908 the same rule was written three ways in three modules, which
  is the only reason calibrating it was a multi-file change. The scan
  carries a positive control, because a scan whose vocabulary has drifted
  reports a clean tree exactly like a clean tree does.
* **The rest of `tests/` (#1579).** Both required gates run every other
  directory too, where 50 raw wall-clock thresholds were found, two of them
  red on unrelated commits once the gates went under `pytest-xdist`. A
  third scan finds the code that MEASURES a duration anywhere outside the
  two timing suites, and holds every test that reaches it to the same two
  rules — no threshold, and a helper as the judge.
* **Laziness.** The ordinary CI invocation collects this package and
  deselects every test in it. Nothing may pay the calibration's ~1s for
  that.
"""

from __future__ import annotations

import ast
import json
import math
import os
import platform
import re
import shlex
import subprocess
import sys
import warnings
from pathlib import Path
from typing import List, Tuple

import pytest
import yaml
from _pytest.mark.expression import Expression

import tests.conftest as root_conftest
from tests.benchmarks import budgets as budget_table
from tests.performance import budgets as performance_table
from tests.wallclock import calibration
from tests.wallclock.assertions import (
    assert_latency_within,
    assert_throughput_at_least,
)
from tests.wallclock.budgets import (
    MAX_REGRESSION_MULTIPLE,
    MIN_REGRESSION_MULTIPLE,
    LatencyBudget,
    ThroughputBudget,
)
from tests.wallclock.collect import PROPOSE_PROFILES
from tests.wallclock.record import PROFILE_ENV, RECORD_ENV

REPO_ROOT = Path(__file__).resolve().parents[3]
BENCHMARK_DIR = REPO_ROOT / "tests" / "benchmarks"

#: ‼ The second directory is the whole of #1557. ``tests/benchmarks/`` is
#: excluded from both required CI gates by ``-m "not benchmark"``;
#: ``tests/performance/`` was not until #2090, so a hand-rolled threshold
#: there could red a REQUIRED check on a diff that changed nothing. #1555
#: scanned only the first, and when #1557 pointed the FIRST version of the
#: scan at the second it reported **zero** violations against **27** live
#: ones —
#: because the vocabulary it matched on (``latency``, ``elapsed``, ``p95``,
#: ``_ms``…) was built from the benchmark suite's variable names and none
#: of ``tests/performance/``'s (``per_record_time``, ``time_per_call``,
#: ``overhead_percentage``…) contain one. The rule below matches on the
#: SHAPE of the comparison instead, so it cannot be escaped by naming.
PERFORMANCE_DIR = REPO_ROOT / "tests" / "performance"
GUARDED_DIRS = (BENCHMARK_DIR, PERFORMANCE_DIR)

#: Where the shared machinery lives. Scanned for the call graph only (it
#: holds the helpers themselves), never for violations.
WALLCLOCK_DIR = REPO_ROOT / "tests" / "wallclock"

WORKFLOW = REPO_ROOT / ".github" / "workflows" / "benchmarks.yml"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci-cd.yml"


#: Both suites' tables in one mapping, for the properties that hold of
#: every anchor regardless of which suite it belongs to. Names are unique
#: across the two tables, and this asserts it rather than assuming it.
ALL_ANCHORS = {**budget_table.ALL_BUDGETS, **performance_table.ALL_BUDGETS}
assert len(ALL_ANCHORS) == len(budget_table.ALL_BUDGETS) + len(
    performance_table.ALL_BUDGETS
), "a budget name is used by both tables; the guard would check only one"


def _table_for(directory: Path):
    return (
        budget_table.ALL_BUDGETS
        if directory == BENCHMARK_DIR
        else performance_table.ALL_BUDGETS
    )


def _suite_sources(directory: Path) -> str:
    return "\n".join(path.read_text() for path in sorted(directory.glob("test_*.py")))


@pytest.fixture(autouse=True)
def _clean_calibration():
    """Every test here starts from an unmeasured, non-absolute process,
    and the process it found is put back afterwards.

    ‼ ``reset_calibration_cache()`` clears ``_scale_used``, which is
    SESSION state: the terminal-summary hook keys on it to decide whether
    to print the scale a red was measured against. pytest collects
    ``tests/performance/`` before ``tests/unit/``, so in benchmarks.yml's
    ``pytest tests/ -m performance`` step (and in both required gates until
    #2090) the calibrated budgets are asserted before this module runs —
    and a bare reset here erased the fact for the whole session, so a red
    performance test shipped with no scale line at all. Measured on the
    first version of this branch: ``pytest tests/performance
    tests/unit/ci/test_benchmark_calibration.py`` printed the line 0
    times, the same two paths in the other order 2.

    ‼ It also does NOT take ``monkeypatch``. Fixtures finalize in reverse
    order of setup, so one that requests ``monkeypatch`` is torn down
    BEFORE it — and ``_pin_calibration`` sets ``_measured`` through
    ``monkeypatch.setattr``, whose undo would then run after this restore
    and put ``None`` back. Measured: with the dependency the line printed
    "not measured (no budget was asserted)" instead of the scale. The
    environment variable is saved and restored by hand for that reason.
    """
    state = calibration.calibration_state()
    previous_env = os.environ.pop(calibration.ABSOLUTE_MODE_ENV, None)
    # CI sets FM_WALLCLOCK_RECORD for the whole run (#1910); recording
    # measures the raw ratio, which these tests must not see happen.
    previous_record = os.environ.pop("FM_WALLCLOCK_RECORD", None)
    calibration.reset_calibration_cache()
    try:
        yield
    finally:
        calibration.reset_calibration_cache()
        calibration.restore_calibration_state(state)
        if previous_env is None:
            os.environ.pop(calibration.ABSOLUTE_MODE_ENV, None)
        else:
            os.environ[calibration.ABSOLUTE_MODE_ENV] = previous_env
        if previous_record is not None:
            os.environ["FM_WALLCLOCK_RECORD"] = previous_record


def _pin_calibration(monkeypatch, seconds: float) -> None:
    """Pretend this machine measured ``seconds`` per calibration repetition."""
    calibration.reset_calibration_cache()
    monkeypatch.setattr(calibration, "_measured", seconds)


def _latency(regression: float, product_target: float = None) -> LatencyBudget:
    """A throwaway latency budget for exercising the comparison itself.

    ``reference`` is derived so the budget sits in the middle of the band
    ``LatencyBudget`` enforces; these probes are about the comparison, not
    about any shipped anchor.
    """
    if product_target is None:
        product_target = regression * 10
    return LatencyBudget(
        "probe",
        regression=regression,
        product_target=product_target,
        reference=regression / 2.5,
    )


def _throughput(regression: float, product_target: float = None) -> ThroughputBudget:
    """Throughput counterpart of ``_latency``."""
    if product_target is None:
        product_target = regression / 10
    return ThroughputBudget(
        "probe",
        regression=regression,
        product_target=product_target,
        reference=regression * 2.5,
    )


# ---------------------------------------------------------------- the scale


class TestCalibrationScale:
    def test_reference_is_a_positive_duration(self):
        assert calibration.CALIBRATION_REFERENCE_SECONDS > 0

    def test_a_machine_at_reference_speed_gets_the_written_thresholds(
        self, monkeypatch
    ):
        _pin_calibration(monkeypatch, calibration.CALIBRATION_REFERENCE_SECONDS)
        assert calibration.calibration_scale() == pytest.approx(1.0)

    def test_a_faster_machine_is_never_held_to_a_tighter_budget(self, monkeypatch):
        # Floored at 1.0. Without this, every developer box — which is
        # typically faster than a shared runner — would start failing
        # benchmarks that pass in CI, and the mechanism meant to remove
        # false reds would be the thing producing them.
        _pin_calibration(monkeypatch, calibration.CALIBRATION_REFERENCE_SECONDS / 4)
        assert calibration.calibration_scale() == 1.0

    def test_a_slower_machine_gets_a_proportionally_larger_budget(self, monkeypatch):
        _pin_calibration(monkeypatch, calibration.CALIBRATION_REFERENCE_SECONDS * 1.28)
        assert calibration.calibration_scale() == pytest.approx(1.28)

    @pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
    def test_absolute_mode_pins_the_scale_and_measures_nothing(
        self, monkeypatch, value
    ):
        monkeypatch.setenv(calibration.ABSOLUTE_MODE_ENV, value)

        def _explode(*_a, **_k):
            raise AssertionError("absolute mode must not measure anything")

        monkeypatch.setattr(calibration, "measure_calibration", _explode)
        assert calibration.calibration_scale() == 1.0

    @pytest.mark.parametrize("value", ["", "0", "false", "no"])
    def test_absolute_mode_is_off_for_anything_else(self, monkeypatch, value):
        monkeypatch.setenv(calibration.ABSOLUTE_MODE_ENV, value)
        assert calibration.absolute_mode() is False

    def test_the_measurement_is_taken_once_per_process(self, monkeypatch):
        calls = []

        def _count(*_a, **_k):
            calls.append(1)
            return calibration.CALIBRATION_REFERENCE_SECONDS

        monkeypatch.setattr(calibration, "measure_calibration", _count)
        calibration.calibration_scale()
        calibration.calibration_scale()
        calibration.calibration_scale()
        assert len(calls) == 1

    def test_nothing_is_measured_until_a_budget_asks(self, monkeypatch):
        # `pytest tests/ -m "not benchmark"` collects tests/benchmarks and
        # deselects all of it. The terminal-summary hook keys on this, so a
        # regression here puts a second of CPU on every CI run.
        def _explode(*_a, **_k):
            raise AssertionError("measured without a budget asking")

        monkeypatch.setattr(calibration, "measure_calibration", _explode)
        assert calibration.scale_was_used() is False
        # Describing must not be a back door into measuring, because the
        # terminal-summary hook is registered on every `pytest tests/` run.
        assert "not measured" in calibration.describe_calibration()

    def test_the_description_names_the_scale_that_was_applied(self, monkeypatch):
        _pin_calibration(monkeypatch, calibration.CALIBRATION_REFERENCE_SECONDS * 2)
        line = calibration.describe_calibration()
        assert "2.00x" in line
        # Describing is not using: only an asserted budget flips the flag
        # the terminal summary keys on.
        assert calibration.scale_was_used() is False
        assert_latency_within(0.001, _latency(1.0), "probe")
        assert calibration.scale_was_used() is True

    def test_the_description_says_so_in_absolute_mode(self, monkeypatch):
        monkeypatch.setenv(calibration.ABSOLUTE_MODE_ENV, "1")
        assert "ABSOLUTE" in calibration.describe_calibration()

    def test_absolute_mode_reports_the_number_when_it_has_one(self, monkeypatch):
        # The nightly job is the only run asserting raw wall-clock, so it is
        # the one whose reds need "slow runner or real regression"
        # disambiguating — and the docs tell the reader to read the scale
        # there. Reporting only "ABSOLUTE mode" would leave them nothing.
        monkeypatch.setenv(calibration.ABSOLUTE_MODE_ENV, "1")
        monkeypatch.setattr(
            calibration, "_measured", calibration.CALIBRATION_REFERENCE_SECONDS * 1.22
        )
        line = calibration.describe_calibration()
        assert "ABSOLUTE" in line
        assert "1.22x" in line
        assert "NOT applied" in line

    def test_a_nan_measurement_still_floors_at_one(self, monkeypatch):
        # `max(1.0, nan)` is 1.0 but `max(nan, 1.0)` is nan, and a nan scale
        # would make every budget nan and every assertion a hard failure.
        # Unreachable today; this pins the argument order against a tidy-up.
        _pin_calibration(monkeypatch, float("nan"))
        assert calibration.calibration_scale() == 1.0


# ---------------------------------------------------- the real measurement


class TestTheWorkloadItself:
    def test_the_workload_is_deterministic(self):
        assert calibration._calibration_work() == calibration._calibration_work()

    def test_a_measurement_is_a_positive_finite_duration(self):
        # A handful of repetitions, not the shipped counts — this test is
        # about the shape of the answer, not its stability.
        #
        # ‼ No upper bound (#1579). This read ``0 < observed < 1.0``: a raw
        # wall-clock ceiling on a real measurement in both required gates,
        # which the #1579 census missed because the clock is read inside
        # ``tests/wallclock/``. What the ceiling was for — the right UNIT —
        # is pinned exactly, on a stub clock, by the median-of-block-minima
        # test below, which fails if the estimator stops returning
        # ``perf_counter`` seconds.
        observed = calibration.measure_calibration(blocks=3, repetitions_per_block=3)
        assert observed > 0
        assert math.isfinite(observed)

    @pytest.mark.parametrize("kwargs", [{"blocks": 0}, {"repetitions_per_block": 0}])
    def test_the_sample_sizes_must_be_positive(self, kwargs):
        with pytest.raises(ValueError):
            calibration.measure_calibration(**kwargs)

    def test_the_estimate_is_the_median_of_block_minima(self, monkeypatch):
        # Driven off a stub clock so the answer is arithmetic, and chosen
        # so the two candidate statistics disagree: the block minima are
        # 10, 4 and 8, whose median is 8, while a plain minimum over every
        # repetition — the estimator this shape exists to replace — would
        # answer 4.
        #
        # perf_counter is read twice per timed repetition (start, end) and
        # not at all for the untimed warm-up, so this is six repetitions
        # lasting 10, 12, 4, 20, 30, 8.
        clock = iter([0, 10, 10, 22, 22, 26, 26, 46, 46, 76, 76, 84])
        monkeypatch.setattr(
            calibration.time, "perf_counter", lambda: float(next(clock))
        )
        result = calibration.measure_calibration(blocks=3, repetitions_per_block=2)
        assert result == 8.0


# ------------------------------------------------------------- the helpers


class TestLatencyBudget:
    def test_passes_under_the_target_at_scale_one(self, monkeypatch):
        _pin_calibration(monkeypatch, calibration.CALIBRATION_REFERENCE_SECONDS)
        assert_latency_within(0.150, _latency(0.200), "probe")

    def test_fails_over_the_target_at_scale_one(self, monkeypatch):
        _pin_calibration(monkeypatch, calibration.CALIBRATION_REFERENCE_SECONDS)
        with pytest.raises(AssertionError) as excinfo:
            assert_latency_within(0.250, _latency(0.200), "probe")
        assert "200ms regression budget" in str(excinfo.value)
        assert "1.00 calibration" in str(excinfo.value)

    def test_the_budget_moves_with_the_scale(self, monkeypatch):
        _pin_calibration(monkeypatch, calibration.CALIBRATION_REFERENCE_SECONDS * 1.5)
        assert_latency_within(0.250, _latency(0.200), "probe")  # 250ms < 200 * 1.5
        with pytest.raises(AssertionError):
            assert_latency_within(0.310, _latency(0.200), "probe")

    def test_the_failure_message_carries_the_detail(self, monkeypatch):
        _pin_calibration(monkeypatch, calibration.CALIBRATION_REFERENCE_SECONDS)
        with pytest.raises(AssertionError) as excinfo:
            assert_latency_within(0.9, _latency(0.1), "probe", "min 900.0ms (n=5)")
        assert "min 900.0ms (n=5)" in str(excinfo.value)

    def test_a_throughput_budget_is_refused(self, monkeypatch):
        # Both budgets are a pair of floats, and handing one to the wrong
        # helper inverts the direction in silence: a throughput floor
        # multiplied by the scale would TIGHTEN on a slow runner, and the
        # numbers are plausible enough that nothing else would notice.
        _pin_calibration(monkeypatch, calibration.CALIBRATION_REFERENCE_SECONDS)
        with pytest.raises(TypeError):
            assert_latency_within(0.150, _throughput(50.0), "probe")


class TestThroughputFloor:
    def test_passes_above_the_floor_at_scale_one(self, monkeypatch):
        _pin_calibration(monkeypatch, calibration.CALIBRATION_REFERENCE_SECONDS)
        assert_throughput_at_least(60.0, _throughput(50.0), "probe")

    def test_fails_below_the_floor_at_scale_one(self, monkeypatch):
        _pin_calibration(monkeypatch, calibration.CALIBRATION_REFERENCE_SECONDS)
        with pytest.raises(AssertionError):
            assert_throughput_at_least(40.0, _throughput(50.0), "probe")

    def test_a_slower_machine_gets_a_LOWER_floor_not_a_higher_one(self, monkeypatch):
        # The direction guard. Throughput is 1/latency; multiplying by the
        # scale here would demand MORE work per second from a machine that
        # was just measured to be slower.
        _pin_calibration(monkeypatch, calibration.CALIBRATION_REFERENCE_SECONDS * 2)
        assert_throughput_at_least(26.0, _throughput(50.0), "probe")  # floor 25/s
        with pytest.raises(AssertionError):
            assert_throughput_at_least(24.0, _throughput(50.0), "probe")

    def test_a_latency_budget_is_refused(self, monkeypatch):
        _pin_calibration(monkeypatch, calibration.CALIBRATION_REFERENCE_SECONDS)
        with pytest.raises(TypeError):
            assert_throughput_at_least(60.0, _latency(0.200), "probe")


# -------------------------------------------- the two numbers, and the split


class TestTheBudgetTable:
    """The shipped anchors, checked against the ruling that set them (#1556).

    The table is data, so these are the assertions that keep it honest. The
    band is also enforced by the dataclasses at import time — which is the
    check that cannot be skipped — and re-asserted here so the property is
    visible as a test rather than only as a constructor side effect.
    """

    def test_every_budget_in_the_suite_is_in_the_table(self):
        # 19 latency/throughput budgets: the 50 #1556 measured, less the 7
        # that judged the removed APICaseService (#1881) and the 24 that
        # judged the retired case-nested session store and its service
        # (#1935). The memory assertions are deliberately NOT among them:
        # megabytes do not scale with machine throughput and #1556
        # re-anchored nothing there.
        #
        # ‼ This count is also the size of the A/B gate's suite. The 1.30
        # threshold (`FM_AB_SUITE`) is backed by a null experiment at 19
        # benchmarks a side (#1963); a change that moves this number
        # materially, or that rebalances the two modules (13 and 6 rows),
        # means re-running that experiment first — the note on
        # `COVERAGE_FLOOR` in `tests/wallclock/ab.py` and
        # `docs/development/testing/performance.md` carry the method.
        assert len(budget_table.ALL_BUDGETS) == 19

    def test_every_budget_in_the_performance_suite_is_in_its_table(self):
        # 21 latency budgets. 27 hand-rolled comparisons went in; four
        # came out as deletions rather than budgets (they measured
        # `asyncio.sleep` granularity), one percentage was folded into the
        # duration beside it, and two more were dropped in review as
        # arithmetically redundant — a per-operation figure that is the
        # per-task one divided by a constant, so its anchor could never
        # fire first. The memory and object-count assertions are not among
        # them, for the same reason as above.
        #
        # +7 in #1579: timings moved here from unit and integration tests the
        # required gates ran as raw wall clock — two sanitizer throughputs,
        # two disabled-shim call costs, vocabulary and timestamp extraction,
        # and extraction beside a hostile line against the Tier-1 timeout.
        #
        # +1 in #1882: a turn's one commit — its p50 against a regression
        # anchor per pull request, its p99 against the commit reserve in the
        # nightly (#1902). One row: the two statistics are of one window.
        #
        # -1 in #2620: the observability shim's no-op ``track``, deleted with
        # the shim.
        #
        # -1 in #3583: the redaction shim's passthrough, deleted with the shim.
        assert len(performance_table.ALL_BUDGETS) == 27

    @pytest.mark.parametrize("name", sorted(ALL_ANCHORS))
    def test_the_anchor_is_2_to_3x_its_measured_reference(self, name):
        budget = ALL_ANCHORS[name]
        if isinstance(budget, ThroughputBudget):
            multiple = budget.reference / budget.regression
        else:
            multiple = budget.regression / budget.reference
        assert (
            MIN_REGRESSION_MULTIPLE <= multiple <= MAX_REGRESSION_MULTIPLE
        ), f"{name} is {multiple:.2f}x its reference"

    @pytest.mark.parametrize("name", sorted(ALL_ANCHORS))
    def test_the_per_pull_request_anchor_is_the_stricter_of_the_two(self, name):
        # The structural fact behind "the nightly is where a product target
        # is asserted": on every budget the per-PR anchor is TIGHTER than
        # the product target, so a green pull request implies the product
        # target held too, and the nightly's job is the wall clock rather
        # than the regression.
        #
        # ‼ The implication needs both numbers to judge ONE statistic. A row
        # in MIXED_STATISTIC_BUDGETS judges two, so it is skipped here by
        # name rather than passed on a premise that is false for it.
        if name in MIXED_STATISTIC_BUDGETS:
            pytest.skip(f"{name}: {MIXED_STATISTIC_BUDGETS[name]}")
        budget = ALL_ANCHORS[name]
        if isinstance(budget, ThroughputBudget):
            assert budget.regression >= budget.product_target
        else:
            assert budget.regression <= budget.product_target

    @pytest.mark.parametrize(
        "kwargs",
        [
            # anchor far above the band: a re-anchor that moved `regression`
            # and forgot `reference`
            dict(regression=0.100, product_target=1.0, reference=0.001),
            # anchor inside the band but looser than the product target
            dict(regression=2.0, product_target=1.0, reference=0.8),
            dict(regression=0.0, product_target=1.0, reference=0.001),
        ],
    )
    def test_a_budget_outside_the_ruling_cannot_be_constructed(self, kwargs):
        with pytest.raises(ValueError):
            LatencyBudget("probe", **kwargs)

    def test_a_throughput_budget_checks_the_band_the_other_way_round(self):
        # reference / regression, because a throughput floor DIVIDES. Using
        # the latency formula here would accept a floor 2.5x ABOVE the
        # measured rate, which fails every run, and reject the correct one.
        ThroughputBudget("probe", regression=80, product_target=50, reference=200)
        with pytest.raises(ValueError):
            ThroughputBudget("probe", regression=200, product_target=50, reference=80)

    @pytest.mark.parametrize("directory", GUARDED_DIRS, ids=lambda d: d.name)
    def test_the_table_names_tests_that_exist(self, directory):
        """A budget pointing at a renamed test is a budget nobody applies."""
        sources = _suite_sources(directory)
        missing = [
            budget.test
            for budget in _table_for(directory).values()
            if f"def {budget.test}(" not in sources
        ]
        assert not missing, missing

    @pytest.mark.parametrize("name", sorted(ALL_ANCHORS))
    def test_every_entry_is_actually_used_by_the_suite(self, name):
        """An unused entry is a number that looks enforced and is not."""
        directory = (
            BENCHMARK_DIR if name in budget_table.ALL_BUDGETS else PERFORMANCE_DIR
        )
        assert name in _suite_sources(
            directory
        ), f"{name} is in the {directory.name} table but no test there uses it"

    def test_every_mixed_statistic_entry_is_a_live_row(self):
        """A stale entry would skip the implication guard for a name that may
        one day be reused by a row that does judge one statistic."""
        stale = sorted(set(MIXED_STATISTIC_BUDGETS) - set(ALL_ANCHORS))
        assert not stale, f"no such budget: {stale}"
        # The one entry is the row whose test picks its statistic by mode;
        # this pins that the declaration and the row agree on which test.
        assert MIXED_STATISTIC_BUDGETS.keys() == {"TURN_COMMIT"}
        assert (
            performance_table.TURN_COMMIT.test
            == "test_the_turn_commit_fits_its_reserve"
        )

    def test_no_test_carries_two_budgets_without_saying_why(self):
        """‼ Two budgets on one test are usually one budget twice.

        Review found two: `avg_operation_time` is exactly
        `avg_task_time / operations_per_task`, so a budget on each is the
        same constraint in different units, and the looser of the pair can
        never fire before the tighter one. Both shipped that way —
        `1.8e-5 x 20 = 3.6e-4` against `3.5e-4`, and `3.5e-4 x 20 = 0.007`
        against `0.007` — and no table check could see it, because nothing
        in the table says what statistic a row judges.

        This one cannot see it either. What it does is refuse the
        SITUATION silently: a test with two budgets has to name, here, the
        two independent timed windows they come from. A rescaling of one
        measurement has no honest entry to write.
        """
        by_test: dict = {}
        for name, budget in sorted(ALL_ANCHORS.items()):
            by_test.setdefault(budget.test, []).append(name)
        doubled = {test: names for test, names in by_test.items() if len(names) > 1}
        undeclared = sorted(set(doubled) - set(INDEPENDENT_MEASUREMENTS))
        assert not undeclared, (
            "these tests carry more than one budget and do not say which "
            "independent measurements they come from: " + ", ".join(undeclared)
        )
        stale = sorted(set(INDEPENDENT_MEASUREMENTS) - set(doubled))
        assert not stale, f"no longer carries two budgets: {stale}"

    @pytest.mark.parametrize("directory", GUARDED_DIRS, ids=lambda d: d.name)
    def test_every_timed_test_in_the_suite_owns_a_budget(self, directory):
        """‼ The direction the two tests above do NOT cover.

        They check the table against the suite. This checks the suite
        against the table: a test that takes a clock reading and is not
        named by any budget is a measurement nobody judges. It is the same
        question ``test_every_measured_test_reaches_a_helper`` asks of the
        call graph, asked of the data instead, and it is here because a
        budget can be deleted without deleting the test that used it.
        """
        named = {budget.test for budget in _table_for(directory).values()}
        unjudged = sorted(
            name
            for _path, name, module in _timed_tests(directory)
            if name not in named and (module, name) not in UNJUDGED_TIMED_TESTS
        )
        assert not unjudged, unjudged


class TestWhichNumberIsAsserted:
    """The #1556 split, driven through the helper rather than described."""

    _BUDGET = LatencyBudget(
        "probe", regression=0.050, product_target=0.500, reference=0.020
    )

    def test_a_pull_request_asserts_the_regression_anchor(self, monkeypatch):
        _pin_calibration(monkeypatch, calibration.CALIBRATION_REFERENCE_SECONDS)
        assert_latency_within(0.049, self._BUDGET, "probe")
        with pytest.raises(AssertionError) as excinfo:
            # Comfortably inside the 500ms product target, and still red:
            # that is the whole point of re-anchoring.
            assert_latency_within(0.100, self._BUDGET, "probe")
        assert "50ms regression budget" in str(excinfo.value)

    def test_the_nightly_asserts_the_raw_product_target(self, monkeypatch):
        monkeypatch.setenv(calibration.ABSOLUTE_MODE_ENV, "1")
        # 100ms is over the regression anchor and under the product target.
        assert_latency_within(0.100, self._BUDGET, "probe")
        with pytest.raises(AssertionError) as excinfo:
            assert_latency_within(0.600, self._BUDGET, "probe")
        assert "500ms product target" in str(excinfo.value)

    def test_the_nightly_target_is_never_scaled(self, monkeypatch):
        # The scale is pinned at 1.0 in absolute mode, so a slow nightly
        # runner gets no relief — which is what makes it a wall-clock
        # question. Pin a 3x machine and check the product target holds.
        monkeypatch.setenv(calibration.ABSOLUTE_MODE_ENV, "1")
        monkeypatch.setattr(
            calibration, "_measured", calibration.CALIBRATION_REFERENCE_SECONDS * 3
        )
        with pytest.raises(AssertionError):
            assert_latency_within(0.600, self._BUDGET, "probe")

    def test_the_throughput_floor_splits_the_same_way(self, monkeypatch):
        budget = ThroughputBudget(
            "probe", regression=80, product_target=50, reference=200
        )
        _pin_calibration(monkeypatch, calibration.CALIBRATION_REFERENCE_SECONDS)
        with pytest.raises(AssertionError):
            assert_throughput_at_least(60.0, budget, "probe")  # under 80/s
        monkeypatch.setenv(calibration.ABSOLUTE_MODE_ENV, "1")
        assert_throughput_at_least(60.0, budget, "probe")  # over 50/s


class TestTheTurnCommitJudge:
    """``judge_turn_commit`` picks its statistic by mode (#1902), held to both
    columns with synthetic timings: the reserve guard (#1882) in the nightly,
    the median per pull request. Hard-coding either percentile fails one."""

    #: A healthy median with a 2.2% tail past the 3.5 s reserve.
    _STALLED_TAIL = [0.08] * 176 + [4.0] * 4

    @staticmethod
    def _judge():
        from tests.performance.test_turn_commit_latency import judge_turn_commit

        return judge_turn_commit

    def test_the_nightly_fails_a_tail_past_the_reserve(self, monkeypatch):
        monkeypatch.setenv(calibration.ABSOLUTE_MODE_ENV, "1")
        with pytest.raises(AssertionError) as excinfo:
            self._judge()(self._STALLED_TAIL)
        assert "product target" in str(excinfo.value)
        assert "p99" in str(excinfo.value)

    def test_a_pull_request_does_not_judge_the_tail(self, monkeypatch):
        # Calibration pinned at 1.0, so 4.0 s against the 0.11 s anchor would
        # fail if the tail were judged here: this is what kills a hard-coded 99.
        _pin_calibration(monkeypatch, calibration.CALIBRATION_REFERENCE_SECONDS)
        self._judge()(self._STALLED_TAIL)

    def test_a_pull_request_fails_a_slower_median(self, monkeypatch):
        _pin_calibration(monkeypatch, calibration.CALIBRATION_REFERENCE_SECONDS)
        with pytest.raises(AssertionError) as excinfo:
            self._judge()([2.0] * 180)
        assert "regression budget" in str(excinfo.value)
        assert "p50" in str(excinfo.value)


class TestDiscrimination:
    """What each comparison can and cannot see, run rather than argued.

    #908's version of this class pinned a **30% regression** against a
    synthetic budget at 95% utilisation, because 95% was the suite's
    thinnest margin then. #1556 re-anchored every budget to 2-3x its
    measured cost, so no budget sits at 95% any more and 30% sensitivity is
    not a property the per-PR gate has. Below are the properties it does
    have — plus the one it gave up, asserted rather than left to be
    rediscovered.

    ``_ANCHOR`` is the shipped shape: a budget 2.5x its measured reference.
    """

    _ANCHOR = 2.5
    _REFERENCE = 0.020
    _BUDGET = LatencyBudget(
        "probe",
        regression=_REFERENCE * _ANCHOR,
        product_target=0.500,
        reference=_REFERENCE,
    )

    def test_a_uniform_1_3x_slowdown_fails_nothing(self, monkeypatch):
        # Unchanged from #908 and still the point: the whole process being
        # 1.3x slower cancels, because the budget moves with it.
        _pin_calibration(monkeypatch, calibration.CALIBRATION_REFERENCE_SECONDS * 1.3)
        assert_latency_within(self._REFERENCE * 1.3, self._BUDGET, "uniform")

    def test_a_gross_regression_fails_its_own_path(self, monkeypatch):
        # 3x: an N+1, a lost index, a sync call on an async path. Measured
        # on the same 1.3x machine, so the two columns differ only in WHERE
        # the extra cost is.
        _pin_calibration(monkeypatch, calibration.CALIBRATION_REFERENCE_SECONDS * 1.3)
        with pytest.raises(AssertionError):
            assert_latency_within(self._REFERENCE * 1.3 * 3.0, self._BUDGET, "gross")

    def test_a_30_percent_regression_does_NOT_fire_per_pull_request(self):
        # ‼ The trade #1556 made, asserted so it cannot be forgotten or
        # quietly claimed back. At 2-3x a path must get 100-200% slower to
        # trip. The alternative was a 1.3-1.5x threshold, and the calibrated
        # noise floor measured 1.07x typical / 1.33x worst — so that
        # threshold would flake, which is how #908 started.
        assert_latency_within(self._REFERENCE * 1.3, self._BUDGET, "drift")

    def test_the_absolute_comparison_keeps_its_30_percent_sensitivity(
        self, monkeypatch
    ):
        # Where 30% detection went: the nightly, against a raw target, on a
        # quiet runner. This pins the COMPARISON — a budget at 95% of its
        # product target does catch a 30% regression there, with no scale to
        # absorb it.
        #
        # ‼ It does not claim the shipped suite has that sensitivity. The
        # product targets sit 3.6x to 172x above measured cost, median 35x
        # (``product_target / reference`` per row of the table), so getting
        # 30% out of the nightly means tightening a product target — an
        # owner decision #908's ruling reserved and #1556 did not reopen.
        monkeypatch.setenv(calibration.ABSOLUTE_MODE_ENV, "1")
        tight = LatencyBudget(
            "probe", regression=0.100, product_target=0.200, reference=0.040
        )
        healthy = 0.190  # 95% of the product target
        assert_latency_within(healthy, tight, "at the wall")
        with pytest.raises(AssertionError):
            assert_latency_within(healthy * 1.3, tight, "at the wall")


# ------------------------------------------------- the terminal-summary hook


class _FakeReporter:
    def __init__(self):
        self.lines = []

    def write_sep(self, _char, title):
        self.lines.append(title)

    def write_line(self, line):
        self.lines.append(line)


class TestTerminalSummary:
    """Exercised through the hook, not by calling ``describe_calibration``.

    A hook that is registered on every `pytest tests/` run is worth driving
    the way pytest drives it — the laziness property and the nightly's
    number both live in the hook body, not in the function it calls.
    """

    def test_it_says_nothing_when_no_budget_was_asserted(self, monkeypatch):
        def _explode(*_a, **_k):
            raise AssertionError("measured for a summary nobody asked for")

        monkeypatch.setattr(calibration, "measure_calibration", _explode)
        reporter = _FakeReporter()
        root_conftest.pytest_terminal_summary(reporter, 0, None)
        assert reporter.lines == []

    def test_it_reports_the_scale_once_a_budget_was_asserted(self, monkeypatch):
        _pin_calibration(monkeypatch, calibration.CALIBRATION_REFERENCE_SECONDS * 2)
        assert_latency_within(0.001, _latency(1.0), "probe")
        reporter = _FakeReporter()
        root_conftest.pytest_terminal_summary(reporter, 0, None)
        assert any("2.00x" in line for line in reporter.lines), reporter.lines

    def test_this_modules_fixture_does_not_erase_an_earlier_scale(self):
        """‼ ``tests/performance/`` runs BEFORE this file in a run of both.

        Its budgets are what set the flag the summary keys on, and
        this module's own fixture used to clear it on the way past — so
        the one line a reader needs to tell a slow runner from a
        regression never reached the job log of either required gate.
        Exercised through the fixture body, because the bug was in the
        fixture and not in anything it calls.
        """
        calibration.reset_calibration_cache()
        calibration.restore_calibration_state(
            (calibration.CALIBRATION_REFERENCE_SECONDS * 2, False)
        )
        assert_latency_within(0.001, _latency(1.0), "probe")
        before = calibration.calibration_state()
        assert before[1] is True, "precondition: a budget was asserted"

        body = getattr(_clean_calibration, "__wrapped__", _clean_calibration)
        generator = body()
        next(generator)
        assert (
            calibration.scale_was_used() is False
        ), "a test in this file must still start from a clean slate"
        with pytest.raises(StopIteration):
            next(generator)

        assert (
            calibration.calibration_state() == before
        ), "the fixture must put back the measurement AND the flag it found"

    def test_the_summary_still_reports_after_this_module_has_run(self):
        """The property above, read out where it is consumed."""
        calibration.reset_calibration_cache()
        calibration.restore_calibration_state(
            (calibration.CALIBRATION_REFERENCE_SECONDS * 2, False)
        )
        assert_latency_within(0.001, _latency(1.0), "probe")

        body = getattr(_clean_calibration, "__wrapped__", _clean_calibration)
        generator = body()
        next(generator)
        with pytest.raises(StopIteration):
            next(generator)

        reporter = _FakeReporter()
        root_conftest.pytest_terminal_summary(reporter, 0, None)
        assert any("2.00x" in line for line in reporter.lines), reporter.lines

    def test_absolute_mode_measures_for_the_report(self, monkeypatch):
        # The nightly path. `calibration_scale()` short-circuits before
        # measuring in absolute mode, so if the hook did not take the
        # measurement itself the one job that needs the number would ship
        # without it.
        monkeypatch.setenv(calibration.ABSOLUTE_MODE_ENV, "1")
        calls = []

        def _count(*_a, **_k):
            calls.append(1)
            return calibration.CALIBRATION_REFERENCE_SECONDS * 1.5

        monkeypatch.setattr(calibration, "measure_calibration", _count)
        assert_latency_within(0.001, _latency(1.0), "probe")
        assert calls == [], "the scale must not measure in absolute mode"

        reporter = _FakeReporter()
        root_conftest.pytest_terminal_summary(reporter, 0, None)
        assert calls == [1], "the summary must measure in absolute mode"
        body = " ".join(reporter.lines)
        assert "ABSOLUTE" in body and "1.50x" in body, body


# -------------------------------------------- one comparison site, scanned
#
# #1555 scanned for `assert <timing-word> <op> <numeric literal>` in
# `tests/benchmarks/`. #1557 pointed that scan at `tests/performance/` and
# it returned **zero** against **27** live hand-rolled comparisons, because
# its vocabulary (`latency`, `elapsed`, `p95`, `_ms`, …) was read off the
# benchmark suite's variable names and `tests/performance/` used none of
# them — `per_record_time`, `time_per_call`, `overhead_percentage`. A guard
# keyed on what a variable is CALLED is defeated by calling it something
# else, which is not a hypothetical: it had already happened, in the one
# directory that ran in both required gates.
#
# So the rule below keys on the SHAPE of the comparison and nothing else,
# and it is an over-approximation on purpose. Measured cost over the
# widened scope: **9 findings** — eight memory, object-count or GC
# assertions, plus one argument validation — listed with their reasons in
# `THRESHOLD_ALLOWLIST`, and the count asserted below. #1555's
# version expressed the same carve-out by simply never naming those
# variables, which is a silent allowlist; this one is a written list that
# fails when an entry stops matching anything.
#
# The shape rule is still a syntax rule, so `test_every_measured_test_
# reaches_a_helper` below asks the other question — does every test that
# takes a clock reading end up at a helper, by any route — which no
# spelling escapes.


#: Ordering operators. Equality is excluded on principle rather than to
#: quieten the scan: a budget is never "exactly", so `== 0.3` is always a
#: correctness assertion. (There are 7 in the guarded directories.)
ORDERING_OPS = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)

#: Spellings of the same comparison that are not an operator. None are
#: live anywhere in this repository (measured: 0 ``assertLess`` family, 0
#: ``operator.lt`` family across ``tests/`` and ``faultmaven/``), which is
#: exactly why they are covered — a shape with no live sites costs nothing
#: to guard and is the easy one to reach for once the obvious ones are
#: closed.
COMPARISON_CALLS = (
    "assertLess",
    "assertLessEqual",
    "assertGreater",
    "assertGreaterEqual",
)
#: ``operator.lt(elapsed, 0.2)``. Matched on the ``operator.`` prefix so a
#: local ``lt`` helper is not mistaken for one.
OPERATOR_COMPARISONS = ("lt", "le", "gt", "ge")

#: Comparisons the scan must NOT flag, each with the reason it is not a
#: duration. Keyed by (file, the comparison as `ast.unparse` writes it) so
#: the entry survives the line moving, and checked below for being live —
#: an allowlist entry that matches nothing is a suppression nobody reads.
#:
#: ‼ No entry here is a DURATION, and none may become one. Eight are
#: memory, an object count or a GC outcome — megabytes and object counts
#: do not scale with machine throughput, so the calibration must NOT be
#: applied to them — and the ninth is argument validation on a helper.
#: If a duration ever needs an entry, the right answer is a budget.
#: ‼ Keyed on the REPO-RELATIVE path, not the basename. Both guarded
#: directories contain a ``budgets.py``, and ``tests/performance/`` could
#: grow a ``conftest.py`` tomorrow — a basename key would then exempt the
#: same comparison in a file nobody reviewed.
_BENCH = "tests/benchmarks"
_PERF = "tests/performance"
THRESHOLD_ALLOWLIST = {
    (
        f"{_BENCH}/test_memory_usage.py",
        "rss_mb < 1500",
    ): "resident memory, megabytes",
    (
        f"{_BENCH}/test_memory_usage.py",
        "final_memory < 2000",
    ): "resident memory, megabytes",
    (
        f"{_BENCH}/test_memory_usage.py",
        "memory_delta < 100",
    ): "resident memory, megabytes",
    (
        f"{_BENCH}/conftest.py",
        "samples < 1",
    ): "argument validation on measure_min_latency, not a measurement",
    (
        f"{_PERF}/test_context_overhead.py",
        "cleanup_percentage > 80",
    ): "share of contexts the GC reclaimed; a lifetime property",
    (
        f"{_PERF}/test_context_overhead.py",
        "memory_per_worker < 100",
    ): "objects allocated per async worker; an object count",
    (
        f"{_PERF}/test_context_overhead.py",
        "memory_ratio <= count_ratio * 2",
    ): "memory growth against data growth; a ratio of object counts",
    (
        f"{_PERF}/test_logging_overhead.py",
        "object_growth < 1000",
    ): "objects surviving a create/destroy cycle; an object count",
    (
        f"{_PERF}/test_logging_overhead.py",
        "timing_count <= expected_combinations",
    ): "distinct (layer, operation) keys recorded; a count against 4 x 50",
}

#: Tests that take a clock reading and deliberately judge nothing, with the
#: reason. #1557 deleted these three comparisons rather than re-anchoring
#: them: each subtracted a NOMINAL sleep total from a measured one and
#: called the difference overhead, and a bare loop of the same sleeps with
#: no instrumentation at all accounts for most of the result. See
#: `tests/performance/budgets.py` for the measurement.
UNJUDGED_TIMED_TESTS = {
    (
        f"{_PERF}/test_context_overhead.py",
        "test_async_context_propagation_overhead",
    ): "expected work computed serially for concurrent tasks; the figure "
    "came out at -1250% and the comparison could not fail",
    (
        f"{_PERF}/test_logging_overhead.py",
        "test_operation_context_manager_overhead",
    ): "74% of the reported overhead is asyncio.sleep granularity "
    "(19.4ms of 26.3ms, measured)",
    (
        f"{_PERF}/test_logging_overhead.py",
        "test_high_frequency_operations",
    ): "92% of the reported overhead is asyncio.sleep granularity "
    "(97.3ms of 106ms, measured)",
}

#: Tests that carry more than one budget, and the independent timed
#: windows each pair comes from. ‼ "Independent" means separately timed,
#: not merely differently named: a per-operation figure computed by
#: dividing a per-task one is the SAME measurement, and a budget on each
#: is the same constraint twice with the looser half unreachable. Two of
#: those shipped on this branch and were caught in review.
INDEPENDENT_MEASUREMENTS = {
    "test_context_variable_access_speed": "two timed loops, get and set",
    "test_context_copying_performance": (
        "two timed loops, copy_context() and Context.run()"
    ),
    "test_context_isolation_performance": (
        "the wall clock over the gather, and the spread between the "
        "per-task means each task measured for itself"
    ),
}

#: Rows whose two numbers judge two DIFFERENT statistics of one timed window,
#: chosen by mode in the test, and why. For these "a green pull request implies
#: the product target held" is false, so the guard built on it skips them.
MIXED_STATISTIC_BUDGETS = {
    "TURN_COMMIT": (
        "p50 per pull request, p99 in the absolute nightly; a green pull "
        "request does not imply the commit reserve held (#1902)"
    ),
}

#: One planted violation per SHAPE a threshold can be written in, each
#: written so exactly one shape matches it. Two of these are live idioms in
#: this repository rather than hypotheses — measured across `tests/`:
#: `named_bound` has **333** live sites and `chained` **63**, which is why
#: #1556's ruling called them out by name. The other four have 0-1 and are
#: covered because they are free.
PLANTED_PER_SHAPE = {
    "right_literal": "assert elapsed < 0.2",
    "left_literal": "assert 0.2 > elapsed",
    "named_bound": "assert elapsed < BUDGET_SECONDS",
    "chained": "assert 0.0 < elapsed < 0.2",
    "negated": "assert not elapsed > 0.2",
    "unittest": "self.assertLess(elapsed, 0.2)",
    "operator_call": "assert operator.lt(elapsed, 0.2)",
    "if_fail": "if elapsed > 0.2:\n        pytest.fail('slow')",
    "if_raise": "if elapsed > 0.2:\n        raise AssertionError('slow')",
    # #1579: four shapes the top-level check could not see. The first is
    # live outside these directories (``assert all(t < 2.0 for t in ...)``
    # in tests/infrastructure); none is live inside them, so covering all
    # four cost nothing.
    "inside_all": "assert all(t < 0.2 for t in times)",
    "inside_a_boolean": "assert ok and elapsed < 0.2",
    "assert_true": "self.assertTrue(elapsed < 0.2)",
    "compared_to_true": "assert (elapsed < 0.2) is True",
    "if_boolean_raise": "if ok and elapsed > 0.2:\n        raise AssertionError('slow')",
}

#: The same corpus #1555 planted, kept as a regression control: whatever
#: the rule becomes, it must still catch every comparison the vocabulary
#: version caught. (`p95` earned its place there by being dead weight; the
#: shape rule does not care about names, so these are now checked as a set
#: rather than one per token.)
PLANTED_VOCABULARY = (
    "assert measured.best < 0.2",
    "assert measured.median < 0.2",
    "assert measured.worst < 0.2",
    "assert p50 < 200",
    "assert p95 < 200",
    "assert p99 < 200",
    "assert throughput > 50",
    "assert latency < 0.2",
    "assert elapsed < 0.2",
    "assert duration < 0.2",
    "assert stats['total_ms'] < 200",
    "assert budget_seconds < 0.2",
    "assert items_per_second > 50",
)

#: Assertions the scan must NOT flag, chosen to pin the two carve-outs the
#: rule makes: equality is never a threshold, and a comparison whose only
#: numeric literal is 0 is an existence check.
PLANTED_NEGATIVES = (
    "assert len(results) == 100",
    "assert threshold == 0.3",
    "assert operations_logged > 0",
    "assert len(metric_calls) > 0",
    "assert elapsed >= 0",
)


def _numeric_literals(node: ast.AST) -> List[float]:
    return [
        child.value
        for child in ast.walk(node)
        if isinstance(child, ast.Constant)
        and isinstance(child.value, (int, float))
        and not isinstance(child.value, bool)
    ]


def _is_threshold_comparison(node: ast.Compare) -> bool:
    """Is this comparison judging a measurement against a bound?

    Two things are NOT, and both are excluded by a property rather than by
    a name:

    * an equality — a budget is never "exactly";
    * a comparison whose only numeric literal is ``0`` — an existence
      check. Note the wording: ``elapsed - 0.2 > 0`` carries a 0.2 as well
      and is caught, which is the form that would otherwise smuggle a
      budget past the exclusion.

    A comparison with NO literal at all IS caught, because that is the
    named-bound idiom (``assert elapsed < BUDGET_SECONDS``) — 333 live
    sites across ``tests/`` and the most obvious way to move a threshold
    out of the scan's reach.
    """
    if not any(isinstance(op, ORDERING_OPS) for op in node.ops):
        return False
    literals = _numeric_literals(node)
    return not (literals and all(value == 0 for value in literals))


def _threshold_comparisons(source: str, filename: str) -> List[Tuple[str, str, int]]:
    """Every hand-rolled threshold comparison in ``source``.

    Returns (filename, enclosing function, source text) triples. The third
    element is the comparison as ``ast.unparse`` writes it rather than a
    line number, because that is what ``THRESHOLD_ALLOWLIST`` is keyed on
    and a line number moves when anything above it does.
    """
    tree = ast.parse(source, filename=filename)
    enclosing: List[str] = []
    found: List[Tuple[str, str, int]] = []

    def _record(node: ast.AST, text: str) -> None:
        found.append((filename, enclosing[-1] if enclosing else "", text))

    class _Walk(ast.NodeVisitor):
        def visit_FunctionDef(self, node):  # noqa: N802 - ast API
            enclosing.append(node.name)
            self.generic_visit(node)
            enclosing.pop()

        visit_AsyncFunctionDef = visit_FunctionDef  # noqa: N815 - ast API

        def visit_Assert(self, node):  # noqa: N802 - ast API
            # EVERY comparison inside the assertion, not only the one at its
            # top (#1579): ``assert all(t < 0.2 for t in ts)``, ``assert ok
            # and t < 0.2`` and ``assert (t < 0.2) is True`` were each
            # invisible to the top-level check. Measured cost of looking
            # inside, over both directories: zero new findings.
            for child in ast.walk(node.test):
                if isinstance(child, ast.Compare) and _is_threshold_comparison(child):
                    _record(node, ast.unparse(child))
            self.generic_visit(node)

        def visit_Call(self, node):  # noqa: N802 - ast API
            func = node.func
            if isinstance(func, ast.Attribute):
                if func.attr in COMPARISON_CALLS:
                    _record(node, ast.unparse(node))
                elif func.attr.startswith("assert"):
                    # ``self.assertTrue(t < 0.2)``: an assert with the
                    # operator moved into an argument.
                    for arg in node.args:
                        for child in ast.walk(arg):
                            if isinstance(
                                child, ast.Compare
                            ) and _is_threshold_comparison(child):
                                _record(node, ast.unparse(child))
                elif (
                    func.attr in OPERATOR_COMPARISONS
                    and ast.unparse(func).startswith("operator.")
                    and _numeric_literals(node)
                ):
                    _record(node, ast.unparse(node))
            self.generic_visit(node)

        def visit_If(self, node):  # noqa: N802 - ast API
            # `if elapsed > 0.2: pytest.fail(...)` and `... : raise
            # AssertionError(...)` are assertions with the word `assert`
            # taken out of them. The second is a live idiom — 10 sites
            # across `tests/`, one of them in `tests/benchmarks/conftest.py`
            # — so covering it costs exactly one allowlist entry, which is
            # cheaper than leaving the shape open.
            compares = [
                child
                for child in ast.walk(node.test)
                if isinstance(child, ast.Compare) and _is_threshold_comparison(child)
            ]
            if compares and any(
                isinstance(child, ast.Raise)
                or (isinstance(child, ast.Call) and "fail" in ast.unparse(child.func))
                for child in ast.walk(node)
            ):
                for compare in compares:
                    _record(node, ast.unparse(compare))
            self.generic_visit(node)

    _Walk().visit(tree)
    return found


def _planted_source(statements=None) -> str:
    """A synthetic module carrying one violation per shape, plus negatives."""
    chosen = (
        list(PLANTED_PER_SHAPE.values()) if statements is None else list(statements)
    )
    body = chosen + list(PLANTED_NEGATIVES)
    return "def test_x(self):\n" + "".join(f"    {line}\n" for line in body)


def _key(path: Path) -> str:
    """This file's identity in the allowlists: its repo-relative path.

    A path outside the repository — the scratch tree the recursion probe
    below builds — keys on itself. It can never match an allowlist entry,
    which is what that probe wants.
    """
    try:
        return path.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def _modules_in(directory: Path) -> List[Path]:
    """‼ RECURSIVE on purpose.

    A non-recursive ``glob`` was the first draft here, and a new
    ``tests/performance/sub/test_x.py`` walked past both rules with nothing
    to show for it. The detector's input is where these go wrong.
    """
    return sorted(directory.rglob("*.py"))


def _scan_directory(directory: Path) -> List[Tuple[str, str, str]]:
    """Every threshold comparison in ``directory``, allowlist NOT applied."""
    hits: List[Tuple[str, str, str]] = []
    for path in _modules_in(directory):
        hits.extend(_threshold_comparisons(path.read_text(), _key(path)))
    return hits


class TestOneComparisonSite:
    def test_the_scan_finds_every_planted_shape(self):
        """Positive control: a drifted rule reads like a clean tree."""
        hits = _threshold_comparisons(_planted_source(), "planted.py")
        assert len(hits) == len(PLANTED_PER_SHAPE)
        assert [h[2] for h in hits] != []

    @pytest.mark.parametrize("shape", sorted(PLANTED_PER_SHAPE))
    def test_every_shape_is_caught_on_its_own(self, shape):
        """Each shape, alone, with the negatives around it.

        Parametrized rather than counted in one pass because a shape that
        stopped being caught would otherwise be masked by the next one —
        which is how `p95` sat dead in the vocabulary version.
        """
        source = _planted_source([PLANTED_PER_SHAPE[shape]])
        hits = _threshold_comparisons(source, "planted.py")
        assert len(hits) == 1, f"{shape!r} is not caught: {PLANTED_PER_SHAPE[shape]!r}"

    def test_it_still_catches_everything_the_vocabulary_version_did(self):
        """#1555's corpus, as a regression control on the rule change."""
        source = _planted_source(PLANTED_VOCABULARY)
        hits = _threshold_comparisons(source, "planted.py")
        assert len(hits) == len(PLANTED_VOCABULARY)

    def test_correctness_assertions_are_never_flagged(self):
        source = "def test_x():\n" + "".join(
            f"    {line}\n" for line in PLANTED_NEGATIVES
        )
        assert _threshold_comparisons(source, "planted.py") == []

    def test_a_zero_bound_hiding_a_budget_is_still_caught(self):
        """The `> 0` carve-out must not be a door.

        `elapsed - 0.2 > 0` is `elapsed < 0.2` with the bound moved to the
        left, and the exclusion is written as "every literal is 0" rather
        than "the right-hand literal is 0" precisely so it does not let
        this through.
        """
        source = "def test_x():\n    assert elapsed - 0.2 > 0\n"
        assert len(_threshold_comparisons(source, "planted.py")) == 1

    @pytest.mark.parametrize("directory", GUARDED_DIRS, ids=lambda d: d.name)
    def test_the_scan_looks_at_every_module_in_scope(self, directory):
        """A guard that watched the wrong directory would be green forever."""
        modules = sorted(path.name for path in directory.glob("*.py"))
        assert "budgets.py" in modules, directory
        assert len([m for m in modules if m.startswith("test_")]) >= 2, directory

    def test_the_performance_suite_is_in_scope_at_all(self):
        """‼ The #1557 defect itself, as a test.

        `tests/performance/` was collected by both required CI gates until
        #2090 and `tests/benchmarks/` was not, so this is the directory where
        a hand-rolled threshold did damage. It was outside the scan for the
        whole of #1555.
        """
        assert PERFORMANCE_DIR in GUARDED_DIRS
        assert PERFORMANCE_DIR.is_dir()

    @pytest.mark.parametrize("directory", GUARDED_DIRS, ids=lambda d: d.name)
    def test_no_threshold_is_compared_outside_the_helpers(self, directory):
        violations = [
            f"{filename}: {text}  (in {func or '<module>'})"
            for filename, func, text in _scan_directory(directory)
            if (filename, text) not in THRESHOLD_ALLOWLIST
        ]
        assert not violations, (
            "latency/throughput thresholds must go through "
            "assert_latency_within / assert_throughput_at_least so the #908 "
            "calibration applies and the #1556 split holds; found: "
            + ", ".join(violations)
        )

    def test_every_allowlist_entry_is_live(self):
        """An entry that matches nothing is a suppression nobody reads.

        It is also how an allowlist outlives the code it was written for:
        the comparison is deleted, the entry stays, and the next reader
        takes it for a statement about the tree.
        """
        seen = {
            (filename, text)
            for directory in GUARDED_DIRS
            for filename, _func, text in _scan_directory(directory)
        }
        dead = sorted(key for key in THRESHOLD_ALLOWLIST if key not in seen)
        assert not dead, dead

    def test_the_allowlist_cost_is_what_was_measured(self):
        """#1557 counted the over-approximation rather than tuning it away.

        Nine findings over the widened scope: eight memory, object-count
        or GC assertions, plus one argument validation. The number is
        asserted so that widening the allowlist is a visible act rather
        than a quiet one.
        """
        assert len(THRESHOLD_ALLOWLIST) == 9

    def test_the_scan_reads_subdirectories_too(self, tmp_path):
        """A nested module is where the next one of these will land.

        The first draft of ``_modules_in`` used a non-recursive ``glob``,
        and a threshold in ``tests/performance/sub/test_x.py`` walked past
        both checks with nothing to show for it.

        ‼ Built in ``tmp_path``, NOT in the directory under test. The
        first version of this test planted the violating module inside
        ``tests/performance/`` while the suite was running: under
        ``-n auto`` — which ``scripts/tests.py``'s ``ci`` and ``ci-full``
        modes pass, and whose default ``--dist load`` splits within a file
        — another worker scanning the same directory would see it and fail
        for real. A kill between the write and the cleanup left it behind
        permanently. Reproduced in review. The scan takes a directory, so
        there is no reason to aim it at a live one.
        """
        nested = tmp_path / "sub" / "deeper"
        nested.mkdir(parents=True)
        (nested / "test_probe.py").write_text("def test_x():\n    assert e < 0.2\n")
        (tmp_path / "test_top.py").write_text("def test_y():\n    assert f < 0.3\n")

        found = {text for _f, _fn, text in _scan_directory(tmp_path)}
        assert "f < 0.3" in found, "the scan lost the top-level module"
        assert "e < 0.2" in found, "the scan did not recurse"


# ------------------------------------------- one comparison site, reachable
#
# The scan above is a syntax rule, and a syntax rule is a list of spellings
# somebody has thought of. This one is not: it asks whether a test that
# takes a clock reading ends up at a helper, following calls, so a new
# spelling, a private wrapper or a comparison written with no `assert` at
# all still has to answer for itself.
#
# It is also the check that would have caught #1555's own blind spot from
# the other side: `tests/performance/`'s 27 comparisons were invisible to
# the vocabulary, but all 26 of its timed tests would have shown up here on
# day one.

CLOCK_FUNCTIONS = frozenset(
    {"perf_counter", "perf_counter_ns", "monotonic", "monotonic_ns", "process_time"}
)
HELPER_FUNCTIONS = frozenset({"assert_latency_within", "assert_throughput_at_least"})


#: What every clock reading below is recorded as, whatever it was spelled.
CLOCK_MARKER = "perf_counter"


def _clock_spellings(tree: ast.AST) -> Tuple[set, set, set]:
    """How a module can read a clock: (names bound to the ``time`` module,
    names bound to the ``timeit`` module, names bound to a clock function).

    ‼ #1940's review planted ``from time import perf_counter as _clock`` around
    a timed loop and the guards stayed green: only a bare ``perf_counter`` or a
    literal ``time.time`` was seen. Every import spelling is resolved here.
    """
    time_modules, timeit_modules, clocks = {"time"}, {"timeit"}, set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "time":
                    time_modules.add(alias.asname or "time")
                elif alias.name == "timeit":
                    timeit_modules.add(alias.asname or "timeit")
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if node.module == "time" and alias.name in TIME_MODULE_CLOCKS:
                    clocks.add(alias.asname or alias.name)
                elif node.module == "timeit" and alias.name == "default_timer":
                    clocks.add(alias.asname or alias.name)
    return time_modules, timeit_modules, clocks


def _call_graph(directories) -> Tuple[dict, list]:
    """Functions in ``directories``, what each calls, and the test ones.

    Returns ``({(module, name): {called names}}, [(path, name, module)])``.
    A clock reading in any spelling — ``time.time()``, ``t.monotonic()``
    after ``import time as t``, a clock imported under another name,
    ``timeit.default_timer`` — also records ``CLOCK_MARKER``, because a
    threshold written against it is no less a threshold for being spelled
    differently or badly measured. Names are only ever ADDED, so no guard
    built on this sees fewer clocks than it did.
    """
    definitions: dict = {}
    tests: list = []
    for directory in directories:
        paths = _modules_in(directory) if directory.is_dir() else [directory]
        for path in paths:
            tree = ast.parse(path.read_text(), filename=_key(path))
            time_modules, timeit_modules, clocks = _clock_spellings(tree)
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                calls = set()
                for child in ast.walk(node):
                    if not isinstance(child, ast.Call):
                        continue
                    func = child.func
                    if isinstance(func, ast.Attribute):
                        calls.add(func.attr)
                        if isinstance(func.value, ast.Name) and (
                            (
                                func.value.id in time_modules
                                and func.attr in TIME_MODULE_CLOCKS
                            )
                            or (
                                func.value.id in timeit_modules
                                and func.attr == "default_timer"
                            )
                        ):
                            calls.add(CLOCK_MARKER)
                    elif isinstance(func, ast.Name):
                        calls.add(func.id)
                        if func.id in clocks:
                            calls.add(CLOCK_MARKER)
                definitions[(_key(path), node.name)] = calls
                if node.name.startswith("test_"):
                    tests.append((path, node.name, _key(path)))
    return definitions, tests


def _reaches(definitions, start, targets, on_ambiguous: bool, stop=None) -> bool:
    """Does ``start`` reach any of ``targets`` through the call graph?

    ``on_ambiguous`` is the answer when a called name is defined in more
    than one scanned module and cannot be resolved. Every caller passes the
    value that produces MORE findings, so an unresolvable name never
    silences the guard.

    ``stop(module, name)``, when given, names resolved functions the search
    does not descend into: a route THROUGH them does not count.
    """
    by_name: dict = {}
    for module, name in definitions:
        by_name.setdefault(name, []).append(module)
    seen = set()
    stack = [start]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        for called in definitions.get(current, ()):
            if called in targets:
                return True
            if (current[0], called) in definitions:
                resolved = (current[0], called)
            elif len(by_name.get(called, [])) == 1:
                resolved = (by_name[called][0], called)
            elif called in by_name:
                return on_ambiguous
            else:
                continue
            if stop is None or not stop(*resolved):
                stack.append(resolved)
    return False


def _timed_tests(directory: Path):
    """(path, test name, module) for every test there that reads a clock."""
    definitions, tests = _call_graph((directory, WALLCLOCK_DIR))
    return [
        (path, name, module)
        for path, name, module in tests
        if _reaches(definitions, (module, name), CLOCK_FUNCTIONS, True)
    ]


class TestEveryMeasurementIsJudged:
    @pytest.mark.parametrize("directory", GUARDED_DIRS, ids=lambda d: d.name)
    def test_every_measured_test_reaches_a_helper(self, directory):
        definitions, _tests = _call_graph((directory, WALLCLOCK_DIR))
        unjudged = [
            f"{module}::{name}"
            for _path, name, module in _timed_tests(directory)
            if not _reaches(definitions, (module, name), HELPER_FUNCTIONS, False)
            and (module, name) not in UNJUDGED_TIMED_TESTS
        ]
        assert not unjudged, (
            "these tests take a clock reading and judge it by some route "
            "other than the helpers, or by no route at all: " + ", ".join(unjudged)
        )

    def test_the_search_follows_a_wrapper(self):
        """‼ The property the first draft of this check got wrong.

        A benchmark module (since retired, #1935) judged its timings through a
        `report_benchmark` wrapper that called `assert_latency_within`. A
        one-level search reported it as unjudged — a false positive that, had
        it been allowlisted instead of read, would have left a real benchmark
        exempt from the guard forever.
        """
        definitions = {
            ("m.py", "test_x"): {"report_p95"},
            ("m.py", "report_p95"): {"assert_latency_within"},
        }
        assert _reaches(definitions, ("m.py", "test_x"), HELPER_FUNCTIONS, False)

    def test_the_search_does_not_invent_a_route(self):
        definitions = {
            ("m.py", "test_x"): {"report_p95"},
            ("m.py", "report_p95"): {"print"},
        }
        assert not _reaches(definitions, ("m.py", "test_x"), HELPER_FUNCTIONS, False)

    def test_it_finds_the_timed_tests_at_all(self):
        """A reachability check that resolved nothing would pass silently."""
        for directory in GUARDED_DIRS:
            assert len(_timed_tests(directory)) >= 10, directory

    def test_every_unjudged_entry_is_live(self):
        live = {
            (module, name)
            for directory in GUARDED_DIRS
            for _path, name, module in _timed_tests(directory)
        }
        dead = sorted(key for key in UNJUDGED_TIMED_TESTS if key not in live)
        assert not dead, dead


# ------------------------------------------ no statistic is one window (#1916)
#
# Both required gates ran ``tests/performance/`` under xdist beside the whole
# suite until #2090, and one timed window cannot tell a preempted runner from a
# regression: #1916 failed a row on ONE ``asyncio.gather`` that stalled for
# 1.2 s. So every judged statistic there is taken over several windows by
# ``tests/wallclock/sampling.py``, which hands each window its clock and
# refuses fewer windows than survive one stall. The rule below makes that
# checkable from the call graph:
#
# * a judged test under ``tests/performance/`` reads no clock except THROUGH
#   the sampler (its ``Window``), so a timed region outside a window is a
#   finding wherever it is written;
# * and it reaches one of the sampler's aggregators, so a statistic is never
#   one window's figure.
#
# * and it never constructs a ``Window`` itself.
#
# A clock reading is resolved through every import spelling
# (``_clock_spellings``): ``time``'s clocks under ``import time as t`` or
# ``from time import perf_counter as _clock``, and ``timeit.default_timer``.
# At run time a ``Window`` can only be opened by an aggregator (a token
# private to ``sampling.py``) and is closed when its window ends, and the
# aggregator refuses ``windows=1``. #1940's review planted two evasions that
# the first version of this rule passed, ``set_window(Window())`` and an
# aliased ``perf_counter``; both are planted below and must fail.

SAMPLING_MODULE = "tests/wallclock/sampling.py"
WINDOW_AGGREGATORS = frozenset(
    {"median_of_windows", "median_of_windows_async", "fastest_of_windows"}
)

#: The one per-commit timer outside the sampler, scanned so the entry below
#: is checked for being live rather than trusted.
TURN_COMMIT_SAMPLES = REPO_ROOT / "tests" / "turn_commit_latency.py"

#: Judged tests whose statistic is an order statistic over MANY samples rather
#: than a statistic over windows, with the reason it survives one stall.
ORDER_STATISTIC_TESTS = {
    (
        f"{_PERF}/test_turn_commit_latency.py",
        "test_the_turn_commit_fits_its_reserve",
    ): "the p50 (per pull request) or p99 (nightly) of 180 commits, each "
    "timed by tests/turn_commit_latency.py: one stalled commit moves the p50 "
    "by one rank (#1902)",
}


def _in_the_sampler(module: str, name: str) -> bool:
    """Where a clock reading is a window's, or the calibration's: not a
    finding. The helpers reach the calibration's own clock."""
    return module == SAMPLING_MODULE or name in HELPER_FUNCTIONS


def _single_window_findings(definitions, tests, scope: str = f"{_PERF}/") -> List[str]:
    """Every judged test under ``scope`` that judges one window."""
    findings = []
    for _path, name, module in tests:
        key = (module, name)
        if not module.startswith(scope) or key in UNJUDGED_TIMED_TESTS:
            continue
        # An unresolvable name counts as judged here: that checks MORE tests.
        if not _reaches(definitions, key, HELPER_FUNCTIONS, True):
            continue  # judges nothing: TestEveryMeasurementIsJudged's question
        if key in ORDER_STATISTIC_TESTS:
            continue
        if _reaches(definitions, key, CLOCK_FUNCTIONS, True, stop=_in_the_sampler):
            findings.append(f"{module}::{name} reads a clock outside {SAMPLING_MODULE}")
        if _reaches(definitions, key, {"Window"}, True, stop=_in_the_sampler):
            findings.append(
                f"{module}::{name} constructs a Window outside an aggregator"
            )
        if not _reaches(definitions, key, WINDOW_AGGREGATORS, False):
            findings.append(
                f"{module}::{name} judges a statistic no window aggregator took"
            )
    return findings


def _performance_graph():
    return _call_graph((PERFORMANCE_DIR, WALLCLOCK_DIR, TURN_COMMIT_SAMPLES))


class TestEveryStatisticIsWindowed:
    def test_no_judged_statistic_is_one_window(self):
        definitions, tests = _performance_graph()
        findings = _single_window_findings(definitions, tests)
        assert not findings, (
            "a judged statistic in tests/performance/ must be taken over "
            "several windows by tests/wallclock/sampling.py (#1916): "
            + "; ".join(findings)
        )

    def test_it_checks_the_judged_tests_at_all(self):
        """A guard whose input came back empty would pass silently."""
        definitions, tests = _performance_graph()
        checked = [
            (module, name)
            for _path, name, module in tests
            if module.startswith(f"{_PERF}/")
            and _reaches(definitions, (module, name), WINDOW_AGGREGATORS, False)
        ]
        assert len(checked) >= 23, checked

    def test_every_order_statistic_entry_is_live(self):
        """Each entry is a judged test that really times outside the sampler;
        otherwise it is a suppression nobody reads."""
        definitions, tests = _performance_graph()
        keys = {(module, name) for _path, name, module in tests}
        for key in ORDER_STATISTIC_TESTS:
            assert key in keys, key
            assert key not in UNJUDGED_TIMED_TESTS, key
            assert _reaches(
                definitions, key, CLOCK_FUNCTIONS, True, stop=_in_the_sampler
            ), key

    _MODULE = f"{_PERF}/test_planted.py"

    def _findings(self, test_calls, extra=None):
        definitions = {
            (self._MODULE, "test_x"): set(test_calls),
            (SAMPLING_MODULE, "seconds"): {"perf_counter"},
            (SAMPLING_MODULE, "median_of_windows"): {"_run"},
            (SAMPLING_MODULE, "_run"): {"measure_once"},
            ("tests/wallclock/assertions.py", "assert_latency_within"): {
                "calibration_scale"
            },
            ("tests/wallclock/calibration.py", "calibration_scale"): {"perf_counter"},
            **(extra or {}),
        }
        tests = [(None, "test_x", self._MODULE)]
        return _single_window_findings(definitions, tests)

    def test_a_windowed_statistic_is_clean(self):
        # The calibration's own clock, behind the helper, is not a finding.
        assert not self._findings(
            {"median_of_windows", "seconds", "assert_latency_within"}
        )

    def test_a_clock_read_in_the_test_is_a_finding(self):
        """#1916's shape: perf_counter around one gather, then the helper."""
        (finding,) = self._findings({"perf_counter", "assert_latency_within"})[:1]
        assert "reads a clock outside" in finding

    def test_a_clock_read_in_a_local_helper_is_a_finding(self):
        findings = self._findings(
            {"_timed", "median_of_windows", "assert_latency_within"},
            extra={(self._MODULE, "_timed"): {"perf_counter"}},
        )
        assert findings and "reads a clock outside" in findings[0]

    def test_one_window_outside_an_aggregator_is_a_finding(self):
        """The sampler's clock with no aggregator around it: one window."""
        findings = self._findings({"seconds", "assert_latency_within"})
        assert findings == [
            f"{self._MODULE}::test_x judges a statistic no window aggregator took"
        ]

    def test_an_unjudged_test_is_not_this_rules_question(self):
        assert not self._findings({"perf_counter", "print"})

    # --- #1940's review: two evasions the first version passed, as source --

    #: A module judging two rows: CONTEXT_GET windowed, CONTEXT_SET one window.
    _TWO_ROWS = (
        "from tests.wallclock import assert_latency_within\n"
        "from tests.wallclock.sampling import Window, median_of_windows\n"
        "{imports}\n"
        "def test_x():\n"
        "    def get_window(window):\n"
        "        return window.seconds(lambda: None)\n"
        "    get = median_of_windows(get_window, windows=5)\n"
        "{set_row}\n"
        "    assert_latency_within(get, CONTEXT_GET, 'get')\n"
        "    assert_latency_within(set_, CONTEXT_SET, 'set')\n"
    )
    _EVASIONS = {
        # E1: Window is a class anyone can construct.
        "hand_built_window": (
            "",
            "    def set_window(window):\n"
            "        return window.seconds(lambda: None)\n"
            "    set_ = set_window(Window())",
            "constructs a Window",
        ),
        # E2: the clock under another name.
        "aliased_perf_counter": (
            "from time import perf_counter as _clock",
            "    started = _clock()\n" "    set_ = _clock() - started",
            "reads a clock outside",
        ),
        "aliased_time_module": (
            "import time as t",
            "    started = t.monotonic()\n" "    set_ = t.monotonic() - started",
            "reads a clock outside",
        ),
        "time_time_ns": (
            "import time",
            "    started = time.time_ns()\n" "    set_ = time.time_ns() - started",
            "reads a clock outside",
        ),
        "timeit_default_timer": (
            "import timeit",
            "    started = timeit.default_timer()\n"
            "    set_ = timeit.default_timer() - started",
            "reads a clock outside",
        ),
        "imported_default_timer": (
            "from timeit import default_timer as tick",
            "    started = tick()\n" "    set_ = tick() - started",
            "reads a clock outside",
        ),
    }

    def _source_findings(self, tmp_path, imports, set_row):
        probe = tmp_path / "probe"
        probe.mkdir()
        (probe / "test_probe.py").write_text(
            self._TWO_ROWS.format(imports=imports, set_row=set_row)
        )
        definitions, tests = _call_graph((probe, WALLCLOCK_DIR))
        return _single_window_findings(definitions, tests, scope=_key(probe))

    @pytest.mark.parametrize("shape", sorted(_EVASIONS))
    def test_a_single_window_beside_a_windowed_row_is_a_finding(self, tmp_path, shape):
        imports, set_row, expected = self._EVASIONS[shape]
        findings = self._source_findings(tmp_path, imports, set_row)
        assert any(expected in finding for finding in findings), findings

    def test_both_rows_windowed_is_clean_as_source(self, tmp_path):
        """The negative control for the evasions: the same module, honest."""
        findings = self._source_findings(
            tmp_path,
            "import time",  # imported and unused: not a reading
            "    set_ = median_of_windows(get_window)",
        )
        assert not findings, findings


class TestTheSampler:
    """``tests/wallclock/sampling.py``, run rather than described."""

    def test_the_median_ignores_one_stalled_window(self):
        from tests.wallclock.sampling import median_of_windows

        readings = iter([0.016, 1.2, 0.017])  # #1916: one gather stalled 1.2 s
        assert median_of_windows(lambda window: next(readings)) == 0.017

    def test_a_regression_moves_every_window_and_so_the_median(self):
        from tests.wallclock.sampling import median_of_windows

        readings = iter([0.064, 0.066, 0.065, 0.070, 0.063])
        assert median_of_windows(lambda window: next(readings), windows=5) == 0.065

    def test_the_async_median_is_the_same_statistic(self):
        import asyncio

        from tests.wallclock.sampling import median_of_windows_async

        readings = iter([0.016, 1.2, 0.017])

        async def measure_once(window):
            await asyncio.sleep(0)
            return next(readings)

        assert asyncio.run(median_of_windows_async(measure_once)) == 0.017

    def test_the_fastest_of_two_already_survives_one_stall(self):
        from tests.wallclock.sampling import fastest_of_windows

        readings = iter([1.2, 0.016])
        assert fastest_of_windows(lambda window: next(readings), windows=2) == 0.016

    @pytest.mark.parametrize("windows", [0, 1, 2])
    def test_a_median_of_fewer_than_three_windows_is_refused(self, windows):
        from tests.wallclock.sampling import median_of_windows

        with pytest.raises(ValueError, match="#1916"):
            median_of_windows(lambda window: 0.1, windows=windows)

    @pytest.mark.parametrize("windows", [0, 1])
    def test_a_minimum_of_one_window_is_refused(self, windows):
        from tests.wallclock.sampling import fastest_of_windows

        with pytest.raises(ValueError, match="#1916"):
            fastest_of_windows(lambda window: 0.1, windows=windows)

    def test_a_window_cannot_be_built_by_hand(self):
        """#1940 review, E1: a hand-built Window would time one window."""
        from tests.wallclock.sampling import Window

        with pytest.raises(TypeError, match="#1916"):
            Window()
        with pytest.raises(TypeError, match="#1916"):
            Window(object())

    def test_a_window_kept_past_its_window_is_closed(self):
        from tests.wallclock.sampling import median_of_windows

        kept = []

        def measure_once(window):
            kept.append(window)
            return window.seconds(lambda: None)

        median_of_windows(measure_once)
        assert len({id(window) for window in kept}) == 3  # one per window
        with pytest.raises(RuntimeError, match="#1916"):
            kept[0].seconds(lambda: None)

    def test_each_window_is_a_separate_call(self):
        """A window builds its own state: measure_once runs once per window."""
        from tests.wallclock.sampling import median_of_windows

        calls = []

        def measure_once(window):
            calls.append(window.seconds(lambda: None))
            return 0.0

        median_of_windows(measure_once, windows=5)
        assert len(calls) == 5
        assert all(seconds >= 0.0 for seconds in calls)


# ------------------------------------ the rest of tests/, in the gates (#1579)
#
# Everything above watches ``tests/benchmarks/`` and ``tests/performance/``.
# Both required gates run ``pytest tests/`` and deselect only the
# ``benchmark`` and (since #2090) ``performance`` markers, so every OTHER
# directory under ``tests/`` runs there too — and #1579 counted 50
# hand-rolled wall-clock thresholds in 18 files of it. After #1651 put both
# gates under ``pytest-xdist`` two of them went red on unrelated commits
# within hours (``2.98 < 2.0``; ``3.7x`` against 3.0).
#
# The rule used above cannot simply be pointed at the rest of ``tests/``.
# It flags every ordering comparison in a directory, which is right where
# every test is a timing test and would flag thousands of ``len(x) > 0``
# elsewhere. So this rule scopes itself to the code that MEASURES:
#
# * a function MEASURES when it subtracts two clock readings — or compares
#   two, the ``deadline = monotonic() + 0.5 ... monotonic() < deadline``
#   idiom — or calls ``timeit``. A clock reading is a ``time`` clock
#   (aliased or not, imported by name or not), an event loop's ``.time()``,
#   or a call to a function that returns one. A single reading used as a
#   TIMESTAMP (``time.time() + 60``, ``now - 55.0``) is not a measurement,
#   which is what keeps the 100-odd timestamp-only tests out of scope.
# * a test is TIMED when it reaches a measuring function through the call
#   graph, which resolves same-module names, ``from x import f``, module
#   aliases and package re-exports across the whole of ``tests/``.
#
# and asks the two questions the rules above ask, of that scope:
#
# * **no threshold** — every ordering comparison inside a timed test or a
#   measuring function, ANYWHERE in its body (not only at the top of an
#   ``assert``: ``assert all(t < 0.2 ...)``, ``ok = e < 0.2``,
#   ``assert a and e < 0.2`` are all live shapes), is a finding unless
#   ``TREE_THRESHOLD_ALLOWLIST`` says why it is not a duration budget;
# * **judged by a helper** — every timed test must reach
#   ``assert_latency_within``, ``assert_throughput_at_least`` or
#   ``assert_linear_growth``, or be named in ``TREE_UNJUDGED_TIMED_TESTS``.
#
# Measured, counted rather than tuned. This scanner, run over origin/main's
# ``tests/`` as #1579 found it: 96 timed tests, 72 comparisons in 17 files
# inside the timed scope, 64 timed tests reaching no judge. After the
# conversions: 56 timed tests, and the only findings left are the nine
# ``TREE_THRESHOLD_ALLOWLIST`` entries and fourteen
# ``TREE_UNJUDGED_TIMED_TESTS`` below, each read and given its reason.

TESTS_ROOT = REPO_ROOT / "tests"

#: Directories the tree-wide rule does not scan for violations, each with the
#: reason. Everything else under ``tests/`` is in scope, and
#: ``test_the_three_scopes_partition_tests`` fails if a file falls through.
TREE_EXCLUDED_DIRS = {
    BENCHMARK_DIR: "stricter rule above: every comparison in the directory",
    PERFORMANCE_DIR: "stricter rule above: every comparison in the directory",
    WALLCLOCK_DIR: "the helpers themselves; scanned for the call graph only",
}

#: Attributes of the ``time`` module that read a clock.
#:
#: ‼ ``datetime.now()`` / ``utcnow()`` are deliberately NOT here, and that is
#: a measured decision rather than an oversight. Counting them costs 38 new
#: findings and 33 unjudged tests on the current tree, every one read: brackets
#: (``before <= stamped <= after``), orderings of stored timestamps, and JWT
#: expiry windows — none a budget on how long code took. A duration measured
#: with ``datetime`` has 0 live sites. If one appears, it is the known miss.
TIME_MODULE_CLOCKS = frozenset(
    {
        "perf_counter",
        "perf_counter_ns",
        "monotonic",
        "monotonic_ns",
        "time",
        "time_ns",
        "process_time",
        "process_time_ns",
        "thread_time",
        "thread_time_ns",
    }
)
#: The same, minus the two whose NAME is too common to trust on any receiver
#: (``histogram.time()``, ``loop.time()`` — the second handled below).
ANY_RECEIVER_CLOCKS = TIME_MODULE_CLOCKS - {"time", "time_ns"}
#: Calls whose result is an event loop, whose ``.time()`` is a clock.
LOOP_FACTORIES = frozenset({"get_event_loop", "get_running_loop", "new_event_loop"})
#: ‼ Clocks that are NOT wall clocks: ``virtual_now`` reads a
#: ``VirtualTimeLoop`` and raises on any other loop
#: (``test_virtual_now_refuses_a_real_loop`` holds it to that), so an elapsed
#: figure built from it is the same on every machine and is not a duration
#: this rule is about. The call graph does not descend into it.
VIRTUAL_CLOCKS = frozenset({"virtual_now"})
#: The judges a timed test may reach.
TREE_JUDGES = HELPER_FUNCTIONS | {"assert_linear_growth"}


def _tree_scope_modules(root: Path = TESTS_ROOT) -> List[Path]:
    """Every module the tree-wide rule scans: ``tests/`` minus the exclusions."""
    return [
        path
        for path in sorted(root.rglob("*.py"))
        if "__pycache__" not in path.parts
        and not any(path.is_relative_to(d) for d in TREE_EXCLUDED_DIRS)
    ]


def _dotted(path: Path, root: Path) -> str:
    parts = path.relative_to(root).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


class _Facts:
    """One function body: its calls and its loop-bound names."""

    __slots__ = ("node", "calls", "loop_names")

    def __init__(self, node: ast.AST) -> None:
        self.node = node
        self.calls: List[ast.Call] = []
        self.loop_names: set = set()


def _one_pass(tree: ast.AST):
    """Every import and every function's facts, in ONE walk of the module.

    A call inside a nested function belongs to every function around it —
    exactly what walking each function separately would say — so the walk
    keeps the stack of enclosing functions and credits all of them. Walking
    each function on its own re-walked every nested body once per level and
    was two thirds of this scan's cost.
    """
    imports: List[ast.AST] = []
    functions: List[_Facts] = []
    enclosing: List[_Facts] = []
    pending: list = [(tree, False)]
    while pending:
        node, leaving = pending.pop()
        if leaving:
            enclosing.pop()
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            facts = _Facts(node)
            functions.append(facts)
            enclosing.append(facts)
            pending.append((node, True))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.append(node)
        elif isinstance(node, ast.Call):
            for facts in enclosing:
                facts.calls.append(node)
        elif (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and _called_name(node.value) in LOOP_FACTORIES
        ):
            bound = {t.id for t in node.targets if isinstance(t, ast.Name)}
            for facts in enclosing:
                facts.loop_names.update(bound)
        pending.extend((child, False) for child in ast.iter_child_nodes(node))
    return imports, functions


class _TreeIndex:
    """Functions, calls and clock reads across a set of modules.

    ``root`` is what dotted module names are computed against: the
    repository for the real tree, a scratch directory for planted ones.
    Every function body is walked once, in ``_Facts``; the taint pass runs
    only on the few hundred functions that can reach a clock at all.
    """

    def __init__(self, paths: List[Path], root: Path) -> None:
        self.root = root
        self.by_dotted = {_dotted(p, root): _key(p) for p in paths}
        self.functions: dict = {}
        self.module_names: dict = {}
        for path in paths:
            key = _key(path)
            with warnings.catch_warnings():
                # A module with an invalid escape in a docstring warns on
                # parse; that is its business, not this scan's.
                warnings.simplefilter("ignore", (DeprecationWarning, SyntaxWarning))
                tree = ast.parse(path.read_text(), filename=key)
            imports, functions = _one_pass(tree)
            self.module_names[key] = self._names(path, imports)
            for facts in functions:
                self.functions.setdefault((key, facts.node.name), []).append(facts)
        self.conftests = {
            key: self._conftest_ancestry(
                Path(key) if Path(key).is_absolute() else root / key
            )
            for key in self.module_names
        }
        self.reads_clock = set()
        self.calls: dict = {}
        for fn, bodies in self.functions.items():
            targets = set()
            for facts in bodies:
                # A parameter is how pytest hands a test its fixtures, so a
                # parameter NAMED like a function is an edge to it: the test
                # that takes ``stopwatch`` runs ``stopwatch`` before its body.
                args = facts.node.args
                for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
                    targets.add((fn[0], arg.arg))
                for call in facts.calls:
                    if self._is_clock_call(call, fn[0], facts.loop_names):
                        self.reads_clock.add(fn)
                        continue
                    target = self._target(call, fn[0])
                    if target is not None:
                        targets.add(target)
            self.calls[fn] = targets
        near_a_clock = {
            fn
            for fn, targets in self.calls.items()
            if fn in self.reads_clock
            or any(self.resolve(t) in self.reads_clock for t in targets)
        }
        self.measuring = {fn for fn in near_a_clock if self._measures(fn)}

    # -- names ---------------------------------------------------------------

    def _names(self, path: Path, imports: List[ast.AST]) -> dict:
        """time/timeit aliases, clock names, imported functions, module aliases."""
        names = {
            "time": set(),
            "clock": set(),
            "timeit": set(),
            "imported": {},
            "modules": {},
        }
        package = _dotted(path, self.root).split(".")
        if path.name != "__init__.py":
            package = package[:-1]
        for node in imports:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    local = alias.asname or alias.name
                    if alias.name == "time":
                        names["time"].add(local)
                    elif alias.name == "timeit":
                        names["timeit"].add(local)
                    elif alias.name in self.by_dotted and alias.asname:
                        names["modules"][local] = self.by_dotted[alias.name]
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    anchor = package[: len(package) - (node.level - 1)]
                    base = ".".join(anchor + ([base] if base else []))
                for alias in node.names:
                    local = alias.asname or alias.name
                    if base == "time" and alias.name in TIME_MODULE_CLOCKS:
                        names["clock"].add(local)
                    elif base == "timeit":
                        names["timeit"].add(local)
                    elif f"{base}.{alias.name}" in self.by_dotted:
                        names["modules"][local] = self.by_dotted[f"{base}.{alias.name}"]
                    elif base in self.by_dotted:
                        names["imported"][local] = (self.by_dotted[base], alias.name)
        return names

    def _is_clock_call(self, call: ast.Call, module: str, loop_names: set) -> bool:
        names = self.module_names[module]
        func = call.func
        if isinstance(func, ast.Name):
            return func.id in names["clock"] or func.id in names["timeit"]
        if not isinstance(func, ast.Attribute):
            return False
        receiver = func.value
        if isinstance(receiver, ast.Name):
            if receiver.id in names["time"] and func.attr in TIME_MODULE_CLOCKS:
                return True
            if receiver.id in names["timeit"]:
                return True
        if func.attr in ANY_RECEIVER_CLOCKS:
            return True
        if func.attr == "time":
            if isinstance(receiver, ast.Call) and _called_name(receiver) in (
                LOOP_FACTORIES
            ):
                return True
            if isinstance(receiver, ast.Name) and receiver.id in loop_names:
                return True
        return False

    def _target(self, call: ast.Call, module: str):
        """The (module, name) a call reaches, as far as syntax can say."""
        names = self.module_names[module]
        func = call.func
        if isinstance(func, ast.Name):
            if func.id in VIRTUAL_CLOCKS:
                return None
            return names["imported"].get(func.id, (module, func.id))
        if isinstance(func, ast.Attribute):
            if func.attr in VIRTUAL_CLOCKS:
                return None
            receiver = func.value
            if isinstance(receiver, ast.Name) and receiver.id in names["modules"]:
                return (names["modules"][receiver.id], func.attr)
            return (module, func.attr)
        return None

    def _conftest_ancestry(self, path: Path) -> List[str]:
        """The ``conftest.py`` modules pytest would look in for ``path``'s fixtures."""
        found = []
        directory = path.parent
        while directory.is_relative_to(self.root):
            conftest = directory / "conftest.py"
            if _key(conftest) in self.module_names:
                found.append(_key(conftest))
            if directory == self.root:
                break
            directory = directory.parent
        return found

    def resolve(self, target, depth: int = 0):
        """Follow a target to a defined function.

        Through re-exports, and — the way pytest resolves a fixture — through
        the ``conftest.py`` files above the calling module, nearest first.
        """
        if target in self.functions:
            return target
        module, name = target
        imported = self.module_names.get(module, {}).get("imported", {})
        if depth < 5 and name in imported:
            return self.resolve(imported[name], depth + 1)
        for conftest in self.conftests.get(module, ()):
            if (conftest, name) in self.functions:
                return (conftest, name)
        return None

    # -- measurement ---------------------------------------------------------

    def _tainted(self, expr: ast.AST, tainted: set, module: str, facts) -> bool:
        for node in ast.walk(expr):
            if isinstance(node, ast.Name) and node.id in tainted:
                return True
            if isinstance(node, ast.Call):
                if self._is_clock_call(node, module, facts.loop_names):
                    return True
                target = self._target(node, module)
                if target is not None and self.resolve(target) in self.reads_clock:
                    return True
        return False

    def _measures(self, fn) -> bool:
        module = fn[0]
        for facts in self.functions[fn]:
            scope = facts.node
            tainted: set = set()
            bindings = list(_bindings(scope))
            changed = True
            while changed:
                changed = False
                for targets, value in bindings:
                    if value is None or not self._tainted(
                        value, tainted, module, facts
                    ):
                        continue
                    for target in targets:
                        for name in ast.walk(target):
                            if isinstance(name, ast.Name) and name.id not in tainted:
                                tainted.add(name.id)
                                changed = True

            def is_tainted(expr):
                return self._tainted(expr, tainted, module, facts)

            for node in ast.walk(scope):
                if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub):
                    if is_tainted(node.left) and is_tainted(node.right):
                        return True
                elif isinstance(node, ast.AugAssign) and isinstance(node.op, ast.Sub):
                    if is_tainted(node.target) and is_tainted(node.value):
                        return True
                elif isinstance(node, ast.Compare) and any(
                    isinstance(op, ORDERING_OPS) for op in node.ops
                ):
                    sides = [node.left, *node.comparators]
                    if sum(1 for side in sides if is_tainted(side)) >= 2:
                        return True
            if any(
                isinstance(getattr(c.func, "value", None), ast.Name)
                and c.func.value.id in self.module_names[module]["timeit"]
                for c in facts.calls
            ):
                return True
        return False

    def reaches(self, start, found) -> bool:
        """Does ``start`` reach a function ``found`` accepts, following calls?"""
        seen, stack = set(), [start]
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            if found(current):
                return True
            for target in self.calls.get(current, ()):
                if found(target):
                    return True
                resolved = self.resolve(target)
                if resolved is not None:
                    stack.append(resolved)
        return False


def _called_name(call: ast.Call) -> str:
    func = call.func
    return getattr(func, "attr", None) or getattr(func, "id", "")


def _bindings(scope: ast.AST):
    """(targets, value) for every way ``scope`` binds a name."""
    for node in ast.walk(scope):
        if isinstance(node, ast.Assign):
            yield node.targets, node.value
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
            yield [node.target], node.value
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            yield [node.target], node.iter
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            yield [node.optional_vars], node.context_expr


def _ordering_findings(node: ast.AST) -> List[str]:
    """Every threshold-shaped comparison anywhere in ``node``'s body.

    The same two carve-outs as the directory rule (equality is never a
    budget; a comparison whose only literal is 0 is an existence check),
    applied to EVERY ordering comparison rather than only the one at the top
    of an ``assert``, plus the ``assertLess`` and ``operator.lt`` spellings.
    """
    found = []
    for child in ast.walk(node):
        if isinstance(child, ast.Compare) and _is_threshold_comparison(child):
            found.append(ast.unparse(child))
        elif isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute):
            if child.func.attr in COMPARISON_CALLS or (
                child.func.attr in OPERATOR_COMPARISONS
                and ast.unparse(child.func).startswith("operator.")
                and _numeric_literals(child)
            ):
                found.append(ast.unparse(child))
    return found


def _tree_scan(scope: List[Path], context: List[Path], root: Path = REPO_ROOT):
    """(timed tests, findings, unjudged) for the modules in ``scope``.

    ``context`` is indexed for the call graph as well — the helpers in
    ``tests/wallclock/`` and anything the scope imports from the excluded
    directories — but nothing in it is reported.
    """
    index = _TreeIndex(sorted(set(scope) | set(context)), root)
    in_scope = {_key(p) for p in scope}
    timed = sorted(
        fn
        for fn in index.functions
        if fn[0] in in_scope
        and fn[1].startswith("test_")
        and index.reaches(fn, lambda f: f in index.measuring)
    )
    scanned = set(timed) | {fn for fn in index.measuring if fn[0] in in_scope}
    findings = sorted(
        {
            (fn[0], fn[1], text)
            for fn in scanned
            for facts in index.functions[fn]
            for text in _ordering_findings(facts.node)
        }
    )
    unjudged = sorted(
        fn for fn in timed if not index.reaches(fn, lambda f: f[1] in TREE_JUDGES)
    )
    return timed, findings, unjudged


_TREE_RESULT = None


def _tree_result():
    """The real tree's scan, computed once per process: it parses ~900 files."""
    global _TREE_RESULT
    if _TREE_RESULT is None:
        scope = _tree_scope_modules()
        context = [
            path for directory in TREE_EXCLUDED_DIRS for path in _modules_in(directory)
        ]
        _TREE_RESULT = _tree_scan(scope, context)
    return _TREE_RESULT


#: Comparisons inside the timed scope that are NOT a duration budget, each
#: with the reason. Keyed by (file, the comparison as ``ast.unparse`` writes
#: it), checked for being live, and counted below — widening this is a
#: visible act. ‼ No entry is a budget on a measured duration. If one ever
#: needs to be, the answer is a row in a ``budgets.py`` or a growth check.
_INFRA = "tests/infrastructure"
TREE_THRESHOLD_ALLOWLIST = {
    (
        f"{_INFRA}/test_observability_integration.py",
        "completed_span.end_time > completed_span.start_time",
    ): "ORDERS the span's two timestamps; no bound is involved",
    (
        f"{_INFRA}/test_observability_integration.py",
        "execution_time >= 0.01",
    ): "a FLOOR under an awaited asyncio.sleep(0.01): a slow runner can only "
    "raise the figure, so this cannot go red for being slow",
    (
        f"{_INFRA}/test_observability_integration.py",
        "len(logs) >= 6",
    ): "a count of log records in a test that times its simulated steps",
    (
        f"{_INFRA}/test_observability_integration.py",
        "len(session_logs) >= 6",
    ): "a count of log records in a test that times its simulated steps",
    (
        f"{_INFRA}/test_observability_integration.py",
        "start_log.created < completion_log.created",
    ): "ORDERS two log records' creation stamps; no bound is involved",
    (
        f"{_INFRA}/test_infrastructure_utils.py",
        "time.time() > self.expirations[key]",
    ): "a test double's TTL expiry check (get/exists); the clock is compared "
    "with a deadline it set itself, not a measured duration with a budget",
    (
        "tests/unit/core/investigation/test_turn_budget.py",
        "60 - (after - before) <= remaining <= 60",
    ): "BRACKETED by two readings of the same monotonic clock taken around "
    "the computation: a slower runner widens the lower bound by exactly the "
    "time it took, so no machine speed can put the value outside it",
    (
        "tests/unit/modules/knowledge/test_gate_stays_off_the_event_loop.py",
        "hopped_ticks >= 3",
    ): "a COUNT of event-loop turns, structural rather than temporal: zero "
    "when the gate runs inline however fast the machine, never zero when it "
    "hops to a thread; load raises it",
    (
        "tests/unit/modules/knowledge/test_gate_stays_off_the_event_loop.py",
        "started < t < finished",
    ): "window membership: which heartbeat ticks fell between two readings",
    (
        "tests/unit/modules/agent/tools/test_search_file_regex_worker_2686.py",
        "worker_ticks >= _UNBROKEN_TICKS",
    ): "a COUNT of event-loop turns, as the gate's: zero when the model's "
    "regex runs inline however fast the machine; in its worker, a tenth of "
    "the turns an unbroken loop takes across a search that runs to its CPU "
    "deadline, which load can only lengthen",
    (
        "tests/unit/modules/agent/tools/test_search_file_regex_worker_2686.py",
        "started < t < finished",
    ): "window membership: which heartbeat ticks fell between two readings",
}

#: Timed tests that reach no judge, each with the reason. Checked for being
#: live and counted below.
_CALIBRATION_SELF_TEST = (
    "a test OF the calibration instrument: the call graph reaches "
    "measure_calibration, but the measurement is pinned (_pin_calibration), "
    "stubbed, refused before it starts, or judged only for being a positive "
    "finite number"
)
_SELF = "tests/unit/ci/test_benchmark_calibration.py"
TREE_UNJUDGED_TIMED_TESTS = {
    (
        f"{_INFRA}/test_observability_integration.py",
        "test_real_span_lifecycle",
    ): "judges span ORDER and a floor under an awaited sleep (allowlisted)",
    (
        f"{_INFRA}/test_observability_integration.py",
        "test_real_integrated_observability_workflow",
    ): "records simulated step durations into a mock histogram and never "
    "compares them",
    (
        "tests/unit/core/investigation/test_turn_budget.py",
        "test_the_deadline_is_monotonic_not_wall_clock",
    ): "a bracket, not a budget (allowlisted)",
    (
        "tests/integration/test_turn_rows_commit_with_case_postgres_1882.py",
        "test_the_postgresql_turn_commit_is_measured",
    ): "prints the PostgreSQL commit latency the #1882 commit reserve is sized "
    "from and judges no clock; its SQLite twin is judged by TURN_COMMIT in "
    "tests/performance/",
    (
        "tests/unit/modules/knowledge/test_gate_stays_off_the_event_loop.py",
        "test_the_gate_does_not_stall_the_event_loop",
    ): "judges a count of event-loop turns (allowlisted)",
    (
        "tests/unit/modules/agent/tools/test_search_file_regex_worker_2686.py",
        "test_a_catastrophic_pattern_stops_at_its_bound_off_the_loop",
    ): "judges a count of event-loop turns (allowlisted)",
    (_SELF, "test_a_toggled_tracer_is_re_instrumented_before_the_samples"): (
        "the growth harness's own test (#3327): counts the warm-up calls "
        "before the first calibration, and judges no duration"
    ),
    (_SELF, "test_a_sample_measures_the_function_not_a_tracer_on_it"): (
        "the growth harness's own test (#3327): runs a sample to read which "
        "frames a tracer saw, and judges no duration"
    ),
    (_SELF, "test_a_faster_machine_is_never_held_to_a_tighter_budget"): (
        _CALIBRATION_SELF_TEST
    ),
    (_SELF, "test_a_machine_at_reference_speed_gets_the_written_thresholds"): (
        _CALIBRATION_SELF_TEST
    ),
    (_SELF, "test_a_measurement_is_a_positive_finite_duration"): (
        _CALIBRATION_SELF_TEST
    ),
    (_SELF, "test_a_nan_measurement_still_floors_at_one"): _CALIBRATION_SELF_TEST,
    (_SELF, "test_a_slower_machine_gets_a_proportionally_larger_budget"): (
        _CALIBRATION_SELF_TEST
    ),
    (_SELF, "test_absolute_mode_pins_the_scale_and_measures_nothing"): (
        _CALIBRATION_SELF_TEST
    ),
    (_SELF, "test_it_says_nothing_when_no_budget_was_asserted"): (
        _CALIBRATION_SELF_TEST
    ),
    (_SELF, "test_the_estimate_is_the_median_of_block_minima"): (
        _CALIBRATION_SELF_TEST
    ),
    (_SELF, "test_the_measurement_is_taken_once_per_process"): (_CALIBRATION_SELF_TEST),
    (_SELF, "test_the_sample_sizes_must_be_positive"): _CALIBRATION_SELF_TEST,
}

#: One planted module per shape a wall-clock threshold is written in outside
#: the timing suites. Each is a whole module, because the shapes that matter
#: here span functions: a helper returning a duration, a judge the test
#: calls, a clock imported under another name. Live-site counts across
#: ``tests/`` on the tree #1579 started from are in the comments.
TREE_PLANTED = {
    # 23 sites: the dominant spelling.
    "inline_perf_counter": (
        "import time\n"
        "def test_x():\n"
        "    start = time.perf_counter()\n"
        "    work()\n"
        "    assert time.perf_counter() - start < 0.25\n"
    ),
    # 6: the ladder's shape — the clock is read in a helper and the
    # comparison is on an attribute of what it returns, against a subscript.
    "helper_returns_an_outcome": (
        "import time\n"
        "class Outcome:\n"
        "    def __init__(self, elapsed):\n"
        "        self.elapsed = elapsed\n"
        "def _run():\n"
        "    started = time.monotonic()\n"
        "    work()\n"
        "    return Outcome(time.monotonic() - started)\n"
        "PARAMS = {'turn_seconds': 2.0}\n"
        "def test_x():\n"
        "    outcome = _run()\n"
        "    assert outcome.elapsed < PARAMS['turn_seconds']\n"
    ),
    # 6: the ReDoS file's shape — a helper returns seconds, compared to a name.
    "helper_returns_seconds": (
        "import time\n"
        "BUDGET = 1.0\n"
        "def _once(fn):\n"
        "    start = time.perf_counter()\n"
        "    fn()\n"
        "    return time.perf_counter() - start\n"
        "def test_x():\n"
        "    assert _once(work) < BUDGET\n"
    ),
    # 1 (``all(t < 2.0 ...)``, missed by #1579's own census).
    "inside_all": (
        "import time\n"
        "def test_x():\n"
        "    times = []\n"
        "    for _ in range(3):\n"
        "        s = time.time()\n"
        "        work()\n"
        "        times.append(time.time() - s)\n"
        "    assert all(t < 2.0 for t in times)\n"
    ),
    "inside_a_boolean": (
        "import time\n"
        "def test_x():\n"
        "    s = time.monotonic()\n"
        "    ok = work()\n"
        "    assert ok and time.monotonic() - s < 0.5\n"
    ),
    "bound_to_a_name_first": (
        "import time\n"
        "def test_x():\n"
        "    s = time.monotonic()\n"
        "    work()\n"
        "    fast = time.monotonic() - s < 0.5\n"
        "    assert fast\n"
    ),
    "deadline_idiom": (
        "import time\n"
        "def test_x():\n"
        "    deadline = time.monotonic() + 0.5\n"
        "    work()\n"
        "    assert time.monotonic() < deadline\n"
    ),
    "aliased_module": (
        "import time as std_time\n"
        "def test_x():\n"
        "    s = std_time.time()\n"
        "    work()\n"
        "    assert std_time.time() - s < 1.0\n"
    ),
    "imported_by_name": (
        "from time import perf_counter as clock\n"
        "def test_x():\n"
        "    s = clock()\n"
        "    work()\n"
        "    assert clock() - s < 1.0\n"
    ),
    # 1 (``asyncio.get_event_loop().time()`` in the investigation lifecycle).
    "event_loop_clock": (
        "import asyncio\n"
        "async def test_x():\n"
        "    loop = asyncio.get_running_loop()\n"
        "    s = loop.time()\n"
        "    await work()\n"
        "    assert loop.time() - s < 0.1\n"
    ),
    "event_loop_clock_inline": (
        "import asyncio\n"
        "async def test_x():\n"
        "    a = asyncio.get_event_loop().time()\n"
        "    b = asyncio.get_event_loop().time()\n"
        "    assert abs(a - b) < 0.1\n"
    ),
    "timeit_call": (
        "import timeit\n"
        "def test_x():\n"
        "    assert timeit.timeit(work, number=5) < 0.1\n"
    ),
    "unittest_spelling": (
        "import time\n"
        "class T:\n"
        "    def test_x(self):\n"
        "        s = time.perf_counter()\n"
        "        work()\n"
        "        self.assertLess(time.perf_counter() - s, 0.2)\n"
    ),
    "if_then_fail": (
        "import time, pytest\n"
        "def test_x():\n"
        "    s = time.perf_counter()\n"
        "    work()\n"
        "    if time.perf_counter() - s > 0.2:\n"
        "        pytest.fail('slow')\n"
    ),
    # The growth test's shape before #1579: a RATIO of two durations.
    "ratio_of_durations": (
        "import time\n"
        "def _t(n):\n"
        "    s = time.perf_counter()\n"
        "    work(n)\n"
        "    return time.perf_counter() - s\n"
        "def test_x():\n"
        "    ratio = _t(2) / _t(1)\n"
        "    assert ratio < 3.0\n"
    ),
    # performance/'s shape: a context manager stores the duration on self.
    "stored_on_self": (
        "import time, contextlib\n"
        "class T:\n"
        "    @contextlib.contextmanager\n"
        "    def measure(self):\n"
        "        start = time.perf_counter()\n"
        "        yield\n"
        "        self.measured = time.perf_counter() - start\n"
        "    def test_x(self):\n"
        "        with self.measure():\n"
        "            work()\n"
        "        assert self.measured < 0.1\n"
    ),
}

#: Shapes the NO-THRESHOLD rule cannot see, and which the JUDGE rule must
#: catch instead: the comparison lives where the scan does not look, but the
#: test still measures and never reaches a helper.
TREE_PLANTED_JUDGE_ONLY = {
    "judged_by_a_local_helper": (
        "import time\n"
        "def _check_fast(seconds):\n"
        "    assert seconds < 0.2\n"
        "def test_x():\n"
        "    s = time.perf_counter()\n"
        "    work()\n"
        "    _check_fast(time.perf_counter() - s)\n"
    ),
    "judged_by_isclose": (
        "import math, time\n"
        "def test_x():\n"
        "    s = time.perf_counter()\n"
        "    work()\n"
        "    assert math.isclose(time.perf_counter() - s, 0.0, abs_tol=0.2)\n"
    ),
}

#: Modules the rule must leave alone: time used as a TIMESTAMP, virtual
#: time, and a measurement judged by a helper.
TREE_PLANTED_NEGATIVES = {
    "expiry_timestamp": (
        "import time\n"
        "def test_x():\n"
        "    token = make(exp=time.time() + 60)\n"
        "    assert token.ttl > 30\n"
    ),
    "aged_window": (
        "import time\n"
        "def test_x():\n"
        "    now = time.time()\n"
        "    stamps = [now - 55.0] * 5\n"
        "    assert 1 <= retry_after(stamps) <= 6\n"
    ),
    "virtual_clock": (
        "import asyncio\n"
        "from tests.wallclock import virtual_now\n"
        "async def test_x():\n"
        "    s = virtual_now()\n"
        "    await asyncio.sleep(1)\n"
        "    assert virtual_now() - s < 2\n"
    ),
    "judged_by_the_helper": (
        "import time\n"
        "from tests.wallclock import assert_latency_within\n"
        "def test_x():\n"
        "    s = time.perf_counter()\n"
        "    work()\n"
        "    assert_latency_within(time.perf_counter() - s, BUDGET, 'x')\n"
    ),
}


def _plant(tmp_path: Path, source: str) -> List[Path]:
    module = tmp_path / "test_planted.py"
    module.write_text(source)
    return [module]


def _scan_planted(tmp_path: Path, source: str):
    return _tree_scan(_plant(tmp_path, source), [], root=tmp_path)


class TestTheRestOfTheTree:
    @pytest.mark.parametrize("shape", sorted(TREE_PLANTED))
    def test_every_planted_shape_is_a_finding(self, tmp_path, shape):
        """Each shape, alone, in its own module: a miss cannot hide behind another."""
        timed, findings, unjudged = _scan_planted(tmp_path, TREE_PLANTED[shape])
        assert timed, f"{shape!r}: the test was not recognised as timed"
        assert findings, f"{shape!r}: the threshold was not found"
        assert unjudged, f"{shape!r}: the judge rule did not report it either"

    @pytest.mark.parametrize("shape", sorted(TREE_PLANTED_JUDGE_ONLY))
    def test_a_threshold_the_scan_cannot_see_is_still_unjudged(self, tmp_path, shape):
        timed, _findings, unjudged = _scan_planted(
            tmp_path, TREE_PLANTED_JUDGE_ONLY[shape]
        )
        assert timed and unjudged, f"{shape!r} escaped both rules"

    @pytest.mark.parametrize("shape", sorted(TREE_PLANTED_NEGATIVES))
    def test_what_is_not_a_measurement_is_left_alone(self, tmp_path, shape):
        timed, findings, unjudged = _scan_planted(
            tmp_path, TREE_PLANTED_NEGATIVES[shape]
        )
        assert not findings and not unjudged, (shape, findings, unjudged)

    def test_a_measuring_helper_in_another_module_is_followed(self, tmp_path):
        """``from x import f`` across modules — the ReDoS helpers' shape."""
        (tmp_path / "timing.py").write_text(
            "import time\n"
            "def once(fn):\n"
            "    s = time.perf_counter()\n"
            "    fn()\n"
            "    return time.perf_counter() - s\n"
        )
        (tmp_path / "test_uses_it.py").write_text(
            "from timing import once\n"
            "def test_x():\n"
            "    assert once(work) < 1.0\n"
        )
        scope = [tmp_path / "timing.py", tmp_path / "test_uses_it.py"]
        timed, findings, unjudged = _tree_scan(scope, [], root=tmp_path)
        assert ("test_uses_it.py", "test_x") in [(Path(m).name, n) for m, n in timed]
        assert any("once(work) < 1.0" in f[2] for f in findings)

    def test_a_timing_fixture_in_a_parent_conftest_is_followed(self, tmp_path):
        """A fixture is reached through a PARAMETER, from a conftest above.

        That is pytest's own resolution, and the house idiom for shared
        setup. Without modelling it, a test that took ``stopwatch`` and
        compared what it returned was neither timed nor scanned.
        """
        (tmp_path / "conftest.py").write_text(
            "import time, pytest\n"
            "@pytest.fixture\n"
            "def stopwatch():\n"
            "    def run(fn):\n"
            "        s = time.perf_counter()\n"
            "        fn()\n"
            "        return time.perf_counter() - s\n"
            "    return run\n"
        )
        (tmp_path / "sub").mkdir()
        (tmp_path / "sub" / "test_uses_it.py").write_text(
            "def test_x(stopwatch):\n    assert stopwatch(work) < 0.2\n"
        )
        scope = [tmp_path / "conftest.py", tmp_path / "sub" / "test_uses_it.py"]
        timed, findings, unjudged = _tree_scan(scope, [], root=tmp_path)
        assert [name for _module, name in timed] == ["test_x"]
        assert [text for _m, _f, text in findings] == ["stopwatch(work) < 0.2"]
        assert unjudged

    def test_no_wall_clock_threshold_outside_the_timing_suites(self):
        """‼ The #1579 defect itself, on the real tree."""
        _timed, findings, _unjudged = _tree_result()
        violations = [
            f"{module}::{func}: {text}"
            for module, func, text in findings
            if (module, text) not in TREE_THRESHOLD_ALLOWLIST
        ]
        assert not violations, (
            "wall-clock thresholds in modules both required gates run. Route "
            "a latency through assert_latency_within against a budgets.py "
            "row (tests/performance/), a growth question through "
            "assert_linear_growth, a deadline question onto VirtualTimeLoop "
            "— or measure something that is not a clock: " + "; ".join(violations)
        )

    def test_every_timed_test_outside_the_timing_suites_reaches_a_judge(self):
        _timed, _findings, unjudged = _tree_result()
        stray = [
            f"{module}::{name}"
            for module, name in unjudged
            if (module, name) not in TREE_UNJUDGED_TIMED_TESTS
        ]
        assert not stray, (
            "these tests measure a duration and judge it by some route other "
            "than the helpers, or not at all: " + ", ".join(stray)
        )

    def test_every_tree_allowlist_entry_is_live(self):
        _timed, findings, unjudged = _tree_result()
        seen = {(module, text) for module, _func, text in findings}
        dead = sorted(k for k in TREE_THRESHOLD_ALLOWLIST if k not in seen)
        assert not dead, dead
        dead = sorted(k for k in TREE_UNJUDGED_TIMED_TESTS if k not in set(unjudged))
        assert not dead, dead

    def test_the_tree_allowlist_cost_is_what_was_measured(self):
        """Counted, not tuned: eleven comparisons, eighteen tests.

        The eleven are orderings of timestamps, two counts of log records, a
        floor under a sleep, a bracket, two tick counts with their window
        memberships (the runbook gate's and ``search_file``'s regex worker's,
        #2686) and a test double's TTL check. Ten of the eighteen tests are the
        calibration instrument's own tests, which reach the real measurement
        through the call graph and pin or stub it at run time. Two are the
        growth harness's (#3327): they read which frames a tracer saw and
        count the warm-up calls before a window's samples. One (#1882)
        prints the PostgreSQL measurement a constant is sized from and
        judges nothing on the clock. (#2622 retired document preparation's
        tick count: its responsiveness is an ordering now.)
        """
        assert len(TREE_THRESHOLD_ALLOWLIST) == 11
        assert len(TREE_UNJUDGED_TIMED_TESTS) == 18

    def test_the_three_scopes_partition_tests(self):
        """Every module under tests/ is watched by exactly one rule."""
        everything = {
            p for p in TESTS_ROOT.rglob("*.py") if "__pycache__" not in p.parts
        }
        tree = set(_tree_scope_modules())
        suites = {p for directory in TREE_EXCLUDED_DIRS for p in _modules_in(directory)}
        assert tree | suites == everything
        assert not tree & suites

    def test_the_helpers_directory_holds_no_tests(self):
        """``tests/wallclock/`` is scanned for the call graph ONLY.

        Both required gates collect ``test_*`` there like anywhere else, so a
        test placed in it would be watched by neither rule. It holds none,
        and this is what keeps it that way.
        """
        assert not list(WALLCLOCK_DIR.rglob("test_*.py"))
        tests_in_helpers = [
            f"{_key(path)}::{node.name}"
            for path in _modules_in(WALLCLOCK_DIR)
            for node in ast.walk(ast.parse(path.read_text()))
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test_")
        ]
        assert not tests_in_helpers, tests_in_helpers

    def test_the_rule_looks_where_the_defect_was(self):
        """A rule scoped away from its violations is green forever.

        #1579's census found the thresholds in tests/infrastructure,
        tests/integration and tests/unit. Each must be in scope, and the scan
        must still be resolving timed tests on the real tree — a detector
        whose index silently came back empty would pass every check above
        it. Reach over each SHAPE is what the planted modules prove; this is
        reach over the directories.
        """
        scope = _tree_scope_modules()
        for directory in ("tests/infrastructure", "tests/integration", "tests/unit"):
            inside = [p for p in scope if p.is_relative_to(REPO_ROOT / directory)]
            assert len(inside) >= 20, (directory, len(inside))
        timed, _findings, _unjudged = _tree_result()
        assert len(timed) >= 20, timed

    def test_virtual_now_refuses_a_real_loop(self):
        """The one exemption the rule makes is sound only if this holds."""
        import asyncio

        from tests.wallclock import virtual_now

        async def read():
            return virtual_now()

        with pytest.raises(RuntimeError, match="VirtualTimeLoop"):
            asyncio.run(read())

    def test_the_virtual_loop_charges_nominal_time(self):
        """A 5 s sleep costs 5 virtual seconds and no wall time to speak of."""
        import asyncio

        from tests.wallclock import VirtualTimeLoop, virtual_now

        async def five_seconds():
            started = virtual_now()
            await asyncio.sleep(5)
            return virtual_now() - started

        loop = VirtualTimeLoop()
        try:
            assert loop.run_until_complete(five_seconds()) == 5
        finally:
            loop.close()

    def test_a_cancelled_timer_does_not_move_virtual_time(self):
        """``wait_for`` leaves a cancelled timeout handle in the heap."""
        import asyncio

        from tests.wallclock import VirtualTimeLoop, virtual_now

        async def quick_inside_a_long_timeout():
            await asyncio.wait_for(asyncio.sleep(1), timeout=60)
            await asyncio.sleep(0)
            return virtual_now()

        loop = VirtualTimeLoop()
        try:
            assert loop.run_until_complete(quick_inside_a_long_timeout()) == 1
        finally:
            loop.close()


# -------------------------------------------------------- the growth helper
#
# Two earlier versions of this helper were hollow in ways their own controls
# did not show. The first compared t(16n)/t(n) with 64x, and its quadratic
# control went GREEN on the CI runners while reading 121-124x here: a
# two-size ratio carries the fixed per-call cost on both sides. The second
# took the ratio of differences, but passed whatever a one-sided noise
# allowance could not call super-linear, so a pure quadratic with a moderate
# fixed cost passed (review of #1701, reproduced: F=2000 and F=3000 below,
# 3/3 green). So the rule's invariant is pinned here in arithmetic, over
# every fixed cost, and each measured control is held to both columns. A
# third gap was in the measurement (#1781): each size's figure was the
# minimum of its samples, and on the CI runners one fast sample at one size
# set it. So the measurement is also replayed here from recorded samples.


_BACKTRACKING = re.compile(r"\s+y").search  # every start rescans to the end
_SCAN = re.compile(r"y").search


def _linear(text: str) -> int:
    return sum(1 for _ in text)


def _quadratic(text: str) -> int:
    return sum(text.count(text[i]) for i in range(0, len(text), 8))


def _fixed_cost_only(text: str) -> tuple:
    total = 0
    for i in range(20000):
        total += i
    return total, len(text)


def _fixed_cost_then_linear(text: str) -> tuple:
    total = 0
    for i in range(300):
        total += i
    return total, sum(1 for _ in text)


def _fixed_then_quadratic(fixed: int):
    """The review's reproduction: ``fixed`` iterations, then an n**2 loop."""

    def fn(n: int) -> int:
        total = 0
        for _ in range(fixed):
            total += 1
        for _ in range(n):
            for _ in range(n):
                total += 1
        return total

    return fn


def _fixed_then_linear(fixed: int):
    """The same fixed cost, then linear work of the same unit."""

    def fn(n: int) -> int:
        total = 0
        for _ in range(fixed):
            total += 1
        for _ in range(n):
            total += 1
        return total

    return fn


#: Where the linear fixed-cost control starts: one step higher than the
#: quadratic column's ``small=2``. From 2, the control's last window
#: (``1024, 8192, 65536``) left its fixed cost at ~1-3x the work at that
#: window's smallest size, and raising ``small`` is what the helper's refusal
#: tells a caller to do (#1760). Such readings come from one odd sample at
#: one size, which the helper's per-size figure sheds since #1781.
_FIXED_COST_LINEAR_SMALL = 16


def _assert_failed_as_super_linear(fn, payload_at, small: int, label: str) -> None:
    """A quadratic control: the check must fail it as super-linear.

    A pass is the defect, so it reports the reading it passed on. #1741's
    control passed a quadratic on a CI runner, and ``pytest.raises`` said only
    ``DID NOT RAISE``: nothing to tell which size's figure was off.
    """
    from tests.wallclock import assert_linear_growth

    try:
        growth = assert_linear_growth(fn, payload_at, small=small, label=label)
    except AssertionError as error:
        assert "is the usual cause" in str(error), str(error)
    else:
        pytest.fail(
            f"{label}: passed as linear at sizes {growth.sizes} "
            f"({growth.describe()}); measured {growth.ratio:.1f}x, "
            f"floor {growth.ratio_floor:.1f}x, ceiling {growth.ratio_ceiling:.1f}x"
        )


# ---- arithmetic: the rule, fed exact costs (no clock)

#: Fixed cost relative to the work at the window's smallest size, 0 and
#: 0.1 .. 1e7 in quarter decades.
_FIXED_COSTS = (0.0,) + tuple(10 ** (k / 4) for k in range(-4, 29))
_STEP = 8


def _costs(fixed: float, linear: float, quadratic: float, escalation: int = 0):
    """Exact per-call costs ``C + a*s + q*s**2`` at s = 1, 8, 64, escalated."""
    a = linear * _STEP**escalation
    q = quadratic * _STEP ** (2 * escalation)
    return tuple(fixed + a * s + q * s * s for s in (1, _STEP, _STEP * _STEP))


def _growth(seconds):
    from tests.wallclock.growth import Growth

    return Growth(sizes=(1, _STEP, _STEP * _STEP), seconds=tuple(seconds), step=_STEP)


def _procedure(fixed: float, linear: float, quadratic: float) -> str:
    """What ``measure_growth`` + ``assert_linear_growth`` conclude, noise-free."""
    from tests.wallclock.growth import MAX_ESCALATIONS, UNDECIDED

    for escalation in range(MAX_ESCALATIONS + 1):
        verdict = _growth(_costs(fixed, linear, quadratic, escalation)).verdict
        if verdict != UNDECIDED:
            return verdict
    return "refused"


def test_a_sample_measures_the_function_not_a_tracer_on_it():
    """#3327: a trace function (coverage's, on CI) charges every Python line.
    It sees each size once, from the window's warm-up, so coverage records
    every size's lines; no sample runs under it; it is given back after.
    The counting tracer stands in for coverage's for this test only."""
    from tests.wallclock import growth

    called = []

    def tracer(frame, event, arg):
        if event == "call" and frame.f_code.co_name == "measured":
            called.append(frame.f_locals["n"])
        return None

    def measured(n):
        return sum(range(n))

    original = sys.gettrace()
    sys.settrace(tracer)
    try:
        reading = growth.measure_growth(
            measured,
            lambda size: size,
            small=1000,
            step=8,
            max_escalations=0,
        )
        restored = sys.gettrace() is tracer
    finally:
        sys.settrace(original)

    assert called == [1000, 8000, 64000] == list(reading.sizes), called
    assert restored


@pytest.mark.parametrize(
    "reinstruments, traced, extra",
    [(False, True, 0), (True, True, 1), (True, False, 0)],
)
def test_a_toggled_tracer_is_re_instrumented_before_the_samples(
    monkeypatch, reinstruments, traced, extra
):
    """#3327: on CPython 3.12+ a tracer switched off re-instruments each code
    object at its next run, so with a tracer in place one warm-up at the
    smallest size, untraced, runs before the first calibration; with none, or
    before 3.12, the traced warm-up at each size is all.

    A tracer already in place (coverage's, under ``--cov``) is the one the
    window pauses, so coverage keeps recording this test."""
    from tests.wallclock import growth

    calls = []
    at_calibration = []  # the calls made so far, at each calibration's start
    real_calibrate = growth._calibrate

    def calibrate(fn, payload):
        at_calibration.append(list(calls))
        return real_calibrate(fn, payload)

    def measured(n):
        calls.append((n, sys.gettrace() is not None))
        return sum(range(n))

    monkeypatch.setattr(growth, "_RETRACE_REINSTRUMENTS", reinstruments)
    monkeypatch.setattr(growth, "_calibrate", calibrate)
    original = sys.gettrace()
    if traced and original is None:
        sys.settrace(lambda frame, event, arg: None)
    elif not traced:
        sys.settrace(None)
    try:
        growth.measure_growth(
            measured, lambda size: size, small=1000, step=8, max_escalations=0
        )
    finally:
        sys.settrace(original)

    sizes = [1000, 8000, 64000]
    warm_ups = [(size, traced) for size in sizes] + [(sizes[0], False)] * extra
    assert len(at_calibration) == 3 and at_calibration[0] == warm_ups
    for size, before, after in zip(sizes, at_calibration, at_calibration[1:]):
        # between two calibrations, only the earlier size's untraced calls
        between = after[len(before) :]
        assert after[: len(before)] == before and between, between
        assert set(between) == {(size, False)}, between


def _noisy(seconds, errors):
    """Per-size figures each within an allowance of the truth: |t - m| <= e*m."""
    return [t / (1 + d) for t, d in zip(seconds, errors)]


def _error_grid(eta: float, points: int):
    import itertools

    values = [-eta + 2 * eta * i / (points - 1) for i in range(points)]
    return list(itertools.product(values, repeat=3))


def _adversary_reaches(fixed, linear, quadratic, eta, wanted, points=9):
    """Can per-size errors up to ``eta`` steer the procedure to ``wanted``?

    Each window's error is chosen independently. The adversary wins if some
    window can be made to say ``wanted`` while every window before it can be
    made undecided (so the procedure escalates past it).
    """
    from tests.wallclock.growth import MAX_ESCALATIONS, UNDECIDED

    grid = _error_grid(eta, points)
    for escalation in range(MAX_ESCALATIONS + 1):
        exact = _costs(fixed, linear, quadratic, escalation)
        reachable = {
            _growth([t * (1 + d) for t, d in zip(exact, errors)]).verdict
            for errors in grid
        }
        if wanted in reachable:
            return True
        if UNDECIDED not in reachable:
            return False
    return False


class TestTheGrowthRule:
    """The invariant in ``tests/wallclock/growth.py``, checked over every C."""

    def test_the_true_ratio_does_not_depend_on_the_fixed_cost(self):
        for fixed in _FIXED_COSTS:
            assert _growth(_costs(fixed, 1, 0)).ratio == pytest.approx(8)
            assert _growth(_costs(fixed, 0, 1)).ratio == pytest.approx(64)

    def test_no_fixed_cost_passes_a_quadratic_or_fails_a_linear(self):
        """Noise-free, every window and every C: the wrong verdict never."""
        from tests.wallclock.growth import LINEAR, MAX_ESCALATIONS, SUPER_LINEAR

        for fixed in _FIXED_COSTS:
            for escalation in range(MAX_ESCALATIONS + 1):
                linear = _growth(_costs(fixed, 1, 0, escalation))
                quadratic = _growth(_costs(fixed, 0, 1, escalation))
                assert linear.verdict != SUPER_LINEAR, (fixed, escalation)
                assert quadratic.verdict != LINEAR, (fixed, escalation)

    def test_the_hole_the_review_found_is_closed(self):
        """C/q from 433 to 1364 passed a pure quadratic; now it escalates.

        Since #1781 the gate leaves every one of those windows undecided
        before the two-sided rule is read (their total growth is at most
        10.4), so the loop alone would stay green under a one-sided rule. The
        hole is also held where the gate lets a window decide: ``300 + n**2``
        with ``t(n)`` and ``t(64n)`` read 10% low and ``t(8n)`` 10% high,
        inside both allowances. Its floor is under the bound, so a rule that
        passes whatever it cannot fail would pass it; the two-sided rule
        escalates, and the next window fails it.
        """
        from tests.wallclock.growth import (
            SUPER_LINEAR,
            UNDECIDED,
            growth_bound,
            min_total_growth,
        )

        for fixed in range(434, 1370, 5):
            assert _growth(_costs(fixed, 0, 1)).verdict == UNDECIDED, fixed
            assert _procedure(fixed, 0, 1) == SUPER_LINEAR, fixed

        decidable = _growth(_noisy(_costs(300, 0, 1), (0.1, -0.1, 0.1)))
        assert decidable.total_growth >= min_total_growth(_STEP)
        assert decidable.ratio_floor < growth_bound(_STEP)
        assert decidable.verdict == UNDECIDED
        assert _growth(_costs(300, 0, 1, 1)).verdict == SUPER_LINEAR

    def test_what_the_procedure_concludes_for_every_fixed_cost(self):
        """Quadratic: failed at every C tried. Linear: passed, or refused.

        A linear cost passes once C is under ~5x the work at the smallest
        size; three escalations reach C up to ~2600x. Beyond that it is
        refused as miscalibrated — never failed, never passed unseen. (It was
        ~16x and ~8000x while a pass allowed no more error than a fail,
        #1741.) The gate sits exactly at ~5x (#1781), so neither reach moved
        when it rose from 4 to ``min_total_growth``.
        """
        from tests.wallclock.growth import LINEAR, SUPER_LINEAR

        for fixed in _FIXED_COSTS:
            assert _procedure(fixed, 0, 1) == SUPER_LINEAR, fixed
            expected = LINEAR if fixed <= 2600 else "refused"
            assert _procedure(fixed, 1, 0) == expected, fixed

    def test_inside_the_allowance_no_error_produces_a_wrong_verdict(self):
        """The invariant itself, every C: a linear is never failed with figures
        within ``NOISE_ALLOWANCE``, a quadratic never passed with figures
        within ``PASS_NOISE_ALLOWANCE``."""
        from tests.wallclock.growth import (
            LINEAR,
            MAX_ESCALATIONS,
            NOISE_ALLOWANCE,
            PASS_NOISE_ALLOWANCE,
            SUPER_LINEAR,
        )

        fail_grid = _error_grid(NOISE_ALLOWANCE, 5)
        pass_grid = _error_grid(PASS_NOISE_ALLOWANCE, 5)
        for fixed in _FIXED_COSTS[::2]:
            for escalation in range(MAX_ESCALATIONS + 1):
                for errors in fail_grid:
                    linear = _growth(_noisy(_costs(fixed, 1, 0, escalation), errors))
                    assert linear.verdict != SUPER_LINEAR, (fixed, errors)
                for errors in pass_grid:
                    quad = _growth(_noisy(_costs(fixed, 0, 1, escalation), errors))
                    assert quad.verdict != LINEAR, (fixed, errors)

    def test_a_mixture_is_judged_by_its_true_ratio_over_the_window(self):
        """``C + a*n + q*n**2``: never failed below the bound, never passed above.

        Its true ratio is ``(56a + 4032q) / (7a + 63q)``, which crosses the
        bound where the quadratic term at the largest size is ~2.5x the
        linear term. Checked inside the allowance, at every C and q/a.
        """
        from tests.wallclock.growth import (
            LINEAR,
            NOISE_ALLOWANCE,
            SUPER_LINEAR,
            growth_bound,
        )

        grid = _error_grid(NOISE_ALLOWANCE, 5)
        for fixed in _FIXED_COSTS[::4]:
            for share in (0.001, 0.01, 0.03, 0.039, 0.04, 0.06, 0.1, 1.0):
                exact = _costs(fixed, 1, share)
                true_ratio = _growth(exact).ratio
                for errors in grid:
                    verdict = _growth(_noisy(exact, errors)).verdict
                    if true_ratio < growth_bound(_STEP):
                        assert verdict != SUPER_LINEAR, (fixed, share, errors)
                    else:
                        assert verdict != LINEAR, (fixed, share, errors)

    def test_a_mixture_only_ever_moves_toward_failing(self):
        """More quadratic never reads more linear, at any fixed cost."""
        from tests.wallclock.growth import LINEAR, SUPER_LINEAR, UNDECIDED

        rank = {LINEAR: 0, UNDECIDED: 1, SUPER_LINEAR: 2}
        shares = [i / 10000 for i in range(1, 3000, 7)]
        for fixed in (0.0, 1.0, 5.0, 15.0, 100.0, 1000.0):
            ranks = [rank[_growth(_costs(fixed, 1, s)).verdict] for s in shares]
            assert ranks == sorted(ranks), fixed

    def test_where_a_mixture_is_decided(self):
        """At any C a linear cost alone passes at (C < 5): measured bounds.

        Linear while the quadratic term at the largest size is at most 1/20
        of the linear term; super-linear once it is 8x. In between the window
        escalates, which multiplies that share by 8.
        """
        from tests.wallclock.growth import LINEAR, SUPER_LINEAR

        for fixed in (0.0, 1.0, 2.5, 4.5):
            assert _growth(_costs(fixed, 1, 0.05 / 64)).verdict == LINEAR, fixed
            assert _growth(_costs(fixed, 1, 8 / 64)).verdict == SUPER_LINEAR, fixed

    def test_beyond_the_allowance_a_wrong_verdict_needs_a_large_error(self):
        """The margin, as a per-size error an adversary must reach, any C.

        Computed with this class on its quarter-decade grid of fixed costs,
        in steps of 0.1%: a quadratic can be passed only with an error over
        30.9% per size, a linear failed only over 29.5%. Over every fixed cost
        the exact thresholds are 30.20% and 29.41%, at the fixed costs where a
        noise-free window's growth meets the gate (the next test pins both).
        Under the gate of 4 the grid found 24.0% and 18.3% (exactly 23.5% and
        18.2%; 13.8% for the pass while both sides allowed the same error,
        #1741): the gate took the verdicts where the fixed cost swamps the
        first difference, which is where the adversary won (#1781). The
        positive halves show the search is able to find a win at all.
        """
        from tests.wallclock.growth import LINEAR, SUPER_LINEAR

        costs = _FIXED_COSTS
        assert not any(_adversary_reaches(c, 0, 1, 0.30, LINEAR) for c in costs)
        assert any(_adversary_reaches(c, 0, 1, 0.31, LINEAR) for c in costs)
        assert not any(_adversary_reaches(c, 1, 0, 0.29, SUPER_LINEAR) for c in costs)
        assert any(_adversary_reaches(c, 1, 0, 0.30, SUPER_LINEAR) for c in costs)

    def test_the_worst_cases_sit_where_the_gate_binds(self):
        """The exact adversary's two readings, either side of its thresholds.

        A quadratic at ``C = 389``, where its noise-free growth is the gate,
        read ``t(n)`` and ``t(64n)`` low and ``t(8n)`` high by ``e``: passed
        from ``e`` 30.20%. A linear at ``C = 5`` (``C*`` is 5.0008) read the
        other way: failed from ``e`` 29.41%. Either error keeps ``t3 / t1``
        where it was, so the gate is what the adversary is pressed against:
        read ``t(64n)`` a little lower still and the ceiling is under the
        bound, and only the gate keeps the quadratic from passing.
        """
        from tests.wallclock.growth import (
            LINEAR,
            SUPER_LINEAR,
            UNDECIDED,
            growth_bound,
            min_total_growth,
        )

        def read(exact, signs, error):
            return _growth([t * (1 + s * error) for t, s in zip(exact, signs)])

        quadratic, toward_linear = _costs(389, 0, 1), (-1, 1, -1)
        assert read(quadratic, toward_linear, 0.3010).verdict != LINEAR
        assert read(quadratic, toward_linear, 0.3025).verdict == LINEAR
        pressed = _growth(
            (quadratic[0] * 0.6975, quadratic[1] * 1.3025, quadratic[2] * 0.68)
        )
        assert pressed.ratio_ceiling < growth_bound(_STEP)
        assert pressed.total_growth < min_total_growth(_STEP)
        assert pressed.verdict == UNDECIDED

        linear, toward_quadratic = _costs(5.0, 1, 0), (1, -1, 1)
        assert read(linear, toward_quadratic, 0.2930).verdict != SUPER_LINEAR
        assert read(linear, toward_quadratic, 0.2943).verdict == SUPER_LINEAR

    def test_a_pass_must_survive_twice_the_error_a_fail_does(self, monkeypatch):
        """#1741: the planted ``3000 + n**2`` loop, measured here at sizes 2,
        16 and 128, then the middle figure read 1.5x high, as a loaded runner
        can. The lower half is nearly all fixed cost, so one symmetric
        allowance called that linear and the quadratic passed without the
        window moving up. With the pass side's allowance doubled it is
        undecided and escalates, where the same quadratic fails.

        That reading's total growth (5.5) is now under the gate as well
        (#1781), which leaves it undecided before either allowance is read. So
        the allowance is also held where the gate lets a window decide: the
        same shape at ``300 + n**2`` (total growth 14.6), the middle read
        1.7x high, is linear under one symmetric allowance and undecided
        under the doubled one.
        """
        from tests.wallclock import growth as growth_module
        from tests.wallclock.growth import (
            LINEAR,
            NOISE_ALLOWANCE,
            PASS_NOISE_ALLOWANCE,
            UNDECIDED,
            min_total_growth,
        )

        measured = (146.72, 158.18, 810.95)
        inflated = _growth((measured[0], measured[1] * 1.5, measured[2]))

        assert PASS_NOISE_ALLOWANCE == 2 * NOISE_ALLOWANCE
        assert _growth(measured).verdict == UNDECIDED
        assert inflated.verdict == UNDECIDED
        assert inflated.verdict != LINEAR

        exact = _costs(300, 0, 1)
        decidable = _growth((exact[0], exact[1] * 1.7, exact[2]))
        assert decidable.total_growth >= min_total_growth(_STEP)
        assert decidable.verdict == UNDECIDED
        monkeypatch.setattr(growth_module, "PASS_NOISE_ALLOWANCE", NOISE_ALLOWANCE)
        assert decidable.verdict == LINEAR

    @pytest.mark.parametrize("fixed", [1000, 2000, 3000])
    def test_the_fixed_cost_control_decides_under_ci_measured_noise(
        self, monkeypatch, fixed
    ):
        """#1758's CI error, replayed at every window the linear control reaches.

        #1758's merge-group reading of ``[2000]`` is turned into a per-size
        error against that control's model cost ``2000 + n``, then applied to
        ``fixed + n`` at every window, in seconds. From
        ``_FIXED_COST_LINEAR_SMALL`` the procedure reaches a window where that
        error decides linear, its top one. From ``small=2``, the pre-#1760
        configuration on the same budget, it never decides and is refused
        (#1760). This replays the error at the figures, past the measurement:
        a reading whose middle size is the cheapest per unit is the shape one
        fast middle sample gave the minimum, which the second-smallest sheds
        (#1781, ``TestTheGrowthMeasurement``). Here the figures carry it.
        """
        from tests.wallclock import assert_linear_growth
        from tests.wallclock import growth as growth_module
        from tests.wallclock.growth import (
            DEFAULT_STEP,
            LINEAR,
            MAX_ESCALATIONS,
            UNDECIDED,
            Growth,
            measure_growth,
        )

        measured_sizes = (1024, 8192, 65536)
        measured_seconds = (0.3699e-3, 0.8152e-3, 6.4609e-3)
        # Seconds per unit of ``2000 + n`` at each size, and each relative to
        # the middle size's: about (1.529, 1.0, 1.196).
        per_unit = [t / (2000 + n) for n, t in zip(measured_sizes, measured_seconds)]
        multipliers = tuple(unit / per_unit[1] for unit in per_unit)

        def replayed(fn, payload_at, small, step, repetitions):
            sizes = (small, small * step, small * step * step)
            seconds = tuple(
                (fixed + n) * m * per_unit[1] for n, m in zip(sizes, multipliers)
            )
            return Growth(sizes, seconds, step)

        monkeypatch.setattr(growth_module, "_measure_window", replayed)

        def placeholder(_):  # the replay never calls it: nothing is measured
            raise AssertionError("the replay measures nothing")

        decided = measure_growth(
            placeholder, placeholder, small=_FIXED_COST_LINEAR_SMALL
        )
        top_window = _FIXED_COST_LINEAR_SMALL * DEFAULT_STEP**MAX_ESCALATIONS
        assert decided.verdict == LINEAR, decided.describe()
        assert decided.sizes[0] == top_window, decided.describe()

        pre_1760 = measure_growth(placeholder, placeholder, small=2)
        assert pre_1760.verdict == UNDECIDED, pre_1760.describe()
        with pytest.raises(AssertionError, match="could not decide"):
            assert_linear_growth(
                placeholder,
                placeholder,
                small=2,
                label="the pre-#1760 configuration",
            )

    def test_a_reading_the_noise_explains_is_escalated_not_judged(self):
        """The sshd reader's ``slot-lookalikes`` shape, measured on fixed code.

        ``t2/t1 = 1.12`` and ``t3/t1 = 3.84``: a raw ratio of 22.7, over the
        bound, from a denominator that was noise. Neither verdict: the window
        moves up. A pure quadratic's reading keeps a floor twice the bound.

        That reading's total growth is under the gate (#1781), so the same
        shape is also held where the gate lets a window decide: ``t(8n)``
        read low at a total growth of 12, a raw ratio of 23.4 whose floor,
        13.2, the allowance brings under the bound.
        """
        from tests.wallclock.growth import (
            SUPER_LINEAR,
            UNDECIDED,
            growth_bound,
            min_total_growth,
        )

        noisy_linear = _growth((1.0, 1.12, 3.84))
        pure_quadratic = _growth(_costs(0, 0, 1))
        assert noisy_linear.ratio > growth_bound(_STEP)
        assert noisy_linear.verdict == UNDECIDED

        decidable = _growth((1.0, 1.45, 12.0))
        assert decidable.total_growth >= min_total_growth(_STEP)
        assert decidable.ratio > growth_bound(_STEP)
        assert decidable.verdict == UNDECIDED
        assert pure_quadratic.verdict == SUPER_LINEAR
        assert pure_quadratic.ratio_floor > 2 * growth_bound(_STEP)

    def test_the_bound_is_the_midpoint_of_linear_and_quadratic(self):
        """At step 4 the bound is 8, linear's own value: a linear cost with no
        fixed part reads a ceiling of exactly 8 under the pass allowance, and
        any fixed part raises it. So no noise-free linear cost passes at step
        4 (``C*`` is 0 there), and ``min_total_growth(4)`` is ``4 ** 2``, the
        total growth of a cost with no fixed part."""
        from tests.wallclock import growth_bound, min_total_growth
        from tests.wallclock.growth import UNDECIDED, Growth

        assert growth_bound(8) == 8**1.5
        assert growth_bound(4) == 8.0

        assert min_total_growth(4) == 16.0
        no_fixed_cost = Growth(sizes=(1, 4, 16), seconds=(1.0, 4.0, 16.0), step=4)
        assert no_fixed_cost.ratio_ceiling == pytest.approx(growth_bound(4))
        assert no_fixed_cost.verdict == UNDECIDED

    def test_the_gate_is_where_a_noise_free_linear_cost_first_passes(self):
        """``min_total_growth``: the total growth of ``C* + n`` whose ceiling
        meets the bound, solved here two ways.

        In closed form (the module's, written out again), and by bisecting
        ``ratio_ceiling`` itself. The gate equals the first and does not
        exceed the second, so no noise-free linear window that can pass is
        held back by it: just under ``C*`` the first window passes, just
        over it does not. 11.4986 at step 8 (``C*`` 5.0008), where it was 4
        before #1781.
        """
        from tests.wallclock.growth import (
            LINEAR,
            PASS_NOISE_ALLOWANCE,
            UNDECIDED,
            growth_bound,
            min_total_growth,
        )

        k, p, bound = float(_STEP), PASS_NOISE_ALLOWANCE, growth_bound(_STEP)
        closed_fixed = ((k - 1) * (bound - k) - p * (k + 1) * (bound + k)) / (
            2 * p * (bound + 1)
        )
        closed_gate = (closed_fixed + k * k) / (closed_fixed + 1)
        assert abs(min_total_growth(_STEP) - closed_gate) < 1e-9

        passes, fails = 0.0, 100.0
        assert _growth(_costs(passes, 1, 0)).ratio_ceiling < bound
        assert _growth(_costs(fails, 1, 0)).ratio_ceiling >= bound
        for _ in range(200):
            middle = (passes + fails) / 2
            if _growth(_costs(middle, 1, 0)).ratio_ceiling < bound:
                passes = middle
            else:
                fails = middle
        assert abs(passes - closed_fixed) < 1e-9
        assert min_total_growth(_STEP) <= _growth(_costs(passes, 1, 0)).total_growth
        assert min_total_growth(_STEP) == pytest.approx(11.4986, abs=1e-4)

        assert _growth(_costs(closed_fixed - 1e-6, 1, 0)).verdict == LINEAR
        assert _growth(_costs(closed_fixed + 1e-6, 1, 0)).verdict == UNDECIDED


# ---- replay: the measurement, fed recorded samples (no clock)


class _Recorded:
    """One size's per-call samples in one window, in the order they were taken.

    It stands in for the payload: ``_replay`` hands one out each time the
    measurement builds a size, and ``_replayed_cpu_seconds`` reads it back as
    the clock would have.
    """

    def __init__(self, size: int, per_call):
        self.size = size
        self.per_call = tuple(per_call)
        self.taken = 0


def _replayed_cpu_seconds(fn, payload: _Recorded, calls: int) -> float:
    """``growth._cpu_seconds``, replayed: ``calls`` times the next sample.

    The calibration loop calls with 1, 2, 4, ... calls until a sample reaches
    ``MIN_SAMPLE_SECONDS``. Each of those reads the first recorded sample, and
    the one that settles the count takes it, as the measurement does; every
    call after that is one round's sample. Counts are powers of two, so the
    per-call time the measurement divides back out is the recorded one.
    """
    from tests.wallclock.growth import MAX_CALLS_PER_SAMPLE, MIN_SAMPLE_SECONDS

    seconds = payload.per_call[payload.taken] * calls
    if payload.taken or seconds >= MIN_SAMPLE_SECONDS or calls >= MAX_CALLS_PER_SAMPLE:
        payload.taken += 1
    return seconds


def _replay(monkeypatch, *windows):
    """Have the measurement replay ``windows``: per window, ``(size, samples)``
    for each of its three sizes, in the order the measurement builds them.

    Returns ``payload_at`` and every ``_Recorded``, so a test can check how
    many samples of each the measurement took.
    """
    from tests.wallclock import growth as growth_module

    monkeypatch.setattr(growth_module, "_cpu_seconds", _replayed_cpu_seconds)
    recorded = [
        _Recorded(size, samples) for window in windows for size, samples in window
    ]
    queue = list(recorded)

    def payload_at(size: int) -> _Recorded:
        payload = queue.pop(0)
        assert payload.size == size, (payload.size, size)
        return payload

    return payload_at, recorded


def _untimed(_payload) -> None:
    """The function under test in a replay: only the warm-up calls it."""


def _shaped(sizes, clean, shapes):
    """A window whose samples at each size are its clean cost times a shape."""
    return [
        (size, [cost * factor for factor in shape])
        for size, cost, shape in zip(sizes, clean, shapes)
    ]


#: Every early-window false super-linear CI recorded since 2026-09-15 (#1781):
#: run, sizes, and the per-call figures in ms. Each read ``t(8n)`` at or
#: below ``t(n)``, or within 4% of it, at a total growth of 4.1-10.8.
_CI_EARLY_WINDOW_READINGS = [
    ("redact-38210471923", (256, 2048, 16384), (0.0052, 0.0045, 0.0213)),
    ("redact-38248444848", (256, 2048, 16384), (0.0048, 0.0041, 0.0224)),
    ("redact-37607508169", (256, 2048, 16384), (0.0051, 0.0049, 0.0305)),
    ("redact-38551626267", (256, 2048, 16384), (0.0053, 0.0045, 0.0272)),
    ("linear-2000-38234575913", (128, 1024, 8192), (0.2451, 0.2058, 1.0176)),
    ("linear-2000-36806974464", (128, 1024, 8192), (0.3345, 0.2809, 1.7592)),
    ("sshd-rhost-37742299909", (6, 48, 384), (0.0661, 0.0661, 0.5137)),
    ("sshd-slot-36981120535", (48, 384, 3072), (0.0127, 0.0132, 0.1370)),
]

#: One window of the CI probe (#1781, run 38534921699, ``2000 + n`` under four
#: saturated workers) in ns per unit of work, the first five samples per size.
#: The middle size's fourth read 30% fast; the smallest's read 13% fast in the
#: same round. Recorded at sizes 128-8192, where that control's fixed cost is
#: too large to decide; replayed per unit at 1024-65536, where it decides.
_PROBE_PER_UNIT_NS = (
    (51.6, 50.6, 50.4, 44.0, 50.3),
    (51.1, 51.1, 51.2, 35.6, 51.0),
    (53.3, 53.6, 53.7, 53.0, 53.5),
)
_PROBE_SIZES = (1024, 8192, 65536)

#: CI's false pass of the planted quadratic (run 37004223565, 2026-10-02):
#: ``2000 + n**2`` at sizes 2, 16 and 128, passed as linear on these figures
#: in ms (measured 7.7x).
_CI_FALSE_PASS_MS = (0.0999, 0.3631, 2.3914)


def _probe_window(per_unit_ns=_PROBE_PER_UNIT_NS):
    return [
        (size, [ns * 1e-9 * (2000 + size) for ns in samples])
        for size, samples in zip(_PROBE_SIZES, per_unit_ns)
    ]


class TestTheGrowthMeasurement:
    """The measurement itself, replayed from recorded samples (#1781).

    ``_cpu_seconds`` is replaced by a replay, so ``_calibrate``,
    ``_measure_window``, ``measure_growth`` and the judge run as they do on a
    runner: the figure judged is the one the measurement picks from the
    samples, not one handed to ``Growth``. ``max_escalations=0`` judges one
    window alone.
    """

    @pytest.mark.parametrize(
        "sizes, ms",
        [reading[1:] for reading in _CI_EARLY_WINDOW_READINGS],
        ids=[reading[0] for reading in _CI_EARLY_WINDOW_READINGS],
    )
    def test_a_ci_early_window_false_fail_is_not_super_linear(
        self, monkeypatch, sizes, ms
    ):
        """Replayed as a window whose figures read CI's, it is not failed.

        Its total growth is under ``min_total_growth``: the work does not show
        there, so the window is undecided and would move up (alone, it is
        refused). Under the old gate of 4 the same replay fails as
        super-linear, the false fail CI reported, on the same figures.
        """
        from tests.wallclock import assert_linear_growth
        from tests.wallclock import growth as growth_module
        from tests.wallclock.growth import DEFAULT_REPETITIONS

        figures = [figure * 1e-3 for figure in ms]
        shape = (1.03, 1.0, 1.0, 1.01, 1.05)  # second-smallest of 3 or 5: 1.0
        reading = ", ".join(
            f"{size}: {figure:.4f} ms" for size, figure in zip(sizes, ms)
        )

        def judged():
            payload_at, recorded = _replay(
                monkeypatch, _shaped(sizes, figures, [shape] * 3)
            )
            with pytest.raises(AssertionError) as error:
                assert_linear_growth(
                    _untimed,
                    payload_at,
                    small=sizes[0],
                    label="CI's reading, replayed",
                    max_escalations=0,
                )
            assert reading in str(error.value), str(error.value)
            return str(error.value), [payload.taken for payload in recorded]

        message, taken = judged()
        assert "could not decide" in message, message
        assert taken == [DEFAULT_REPETITIONS] * 3, taken

        # The old gate: failed, after every sample or, where the floor is
        # already twice the bound, once every size has three.
        monkeypatch.setattr(growth_module, "min_total_growth", lambda step: 4.0)
        message, taken = judged()
        assert "is the usual cause" in message, message
        assert taken in ([DEFAULT_REPETITIONS] * 3, [3] * 3), taken

    def test_one_fast_sample_does_not_set_a_size(self, monkeypatch):
        """The probe's middle size, ``51.1, 51.1, 51.2, 35.6, 51.0`` ns per
        unit: the figure reads 51.0, the clean value, and the window decides
        linear. Its minimum, the old figure, read 35.6 and left the window
        undecided — the shape of the five CI refusals at a top window, where
        the middle size was the cheapest per unit.
        """
        from tests.wallclock import assert_linear_growth
        from tests.wallclock.growth import DEFAULT_REPETITIONS, UNDECIDED, Growth

        window = _probe_window()
        payload_at, recorded = _replay(monkeypatch, window)

        growth = assert_linear_growth(
            _untimed,
            payload_at,
            small=_PROBE_SIZES[0],
            label="the probe's window, replayed",
            max_escalations=0,
        )
        assert [payload.taken for payload in recorded] == [DEFAULT_REPETITIONS] * 3
        middle_per_unit_ns = growth.seconds[1] / (2000 + _PROBE_SIZES[1]) * 1e9
        assert middle_per_unit_ns == pytest.approx(51.1, rel=0.02)

        minima = tuple(min(samples) for _, samples in window)
        assert Growth(_PROBE_SIZES, minima, _STEP).verdict == UNDECIDED

    def test_two_fast_samples_at_one_size_can_move_it(self, monkeypatch):
        """The residual the module states: one fast sample per size cannot set
        the figure, two can. With a second fast middle sample the figure reads
        the fast regime, 36.1 ns per unit, and the window no longer decides
        (it would move up). 57 of 14652 saturated probe windows had two fast
        samples of five at one size, and in 56 another size had at most one.
        """
        from tests.wallclock import assert_linear_growth

        second_fast = (51.1, 51.1, 36.1, 35.6, 51.0)
        window = _probe_window(
            (_PROBE_PER_UNIT_NS[0], second_fast, _PROBE_PER_UNIT_NS[2])
        )
        payload_at, _ = _replay(monkeypatch, window)

        with pytest.raises(AssertionError, match="could not decide") as error:
            assert_linear_growth(
                _untimed,
                payload_at,
                small=_PROBE_SIZES[0],
                label="two fast middle samples",
                max_escalations=0,
            )
        middle_ms = 36.1e-9 * (2000 + _PROBE_SIZES[1]) * 1e3
        assert f"{_PROBE_SIZES[1]}: {middle_ms:.4f} ms" in str(error.value)

    def test_one_fast_sample_does_not_pass_a_quadratic(self, monkeypatch):
        """CI's false pass, with each odd figure ONE sample among clean ones.

        ``2000 + n**2`` read 0.0999, 0.3631 and 2.3914 ms at sizes 2, 16 and
        128: per unit of that cost, ``t(n)`` and ``t(64n)`` read 0.31x and
        0.81x the middle size's, and the minimum passed it. Replayed with
        those two values as one sample each among five that read the middle
        size's speed, at that window and the next: the first no longer
        decides (its fixed cost is ~500x the work at its smallest size, past
        the ~390x a quadratic fails from) and the second fails it, ending
        once every size has three samples.
        """
        from tests.wallclock import assert_linear_growth
        from tests.wallclock.growth import LINEAR, Growth

        unit = _CI_FALSE_PASS_MS[1] * 1e-3 / (2000 + 16 * 16)
        fast_first = _CI_FALSE_PASS_MS[0] * 1e-3 / ((2000 + 2 * 2) * unit)
        fast_last = _CI_FALSE_PASS_MS[2] * 1e-3 / ((2000 + 128 * 128) * unit)
        shapes = (
            (1.0, 1.01, 1.0, fast_first, 1.02),
            (1.0, 1.01, 1.0, 1.0, 1.01),
            (1.0, fast_last, 1.01, 1.0, 1.02),
        )

        def window(small):
            sizes = (small, small * _STEP, small * _STEP * _STEP)
            return _shaped(sizes, [(2000 + n * n) * unit for n in sizes], shapes)

        payload_at, recorded = _replay(monkeypatch, window(2), window(16))
        with pytest.raises(AssertionError, match="is the usual cause") as error:
            assert_linear_growth(
                _untimed, payload_at, small=2, label="CI's false pass, replayed"
            )
        assert "(16: " in str(error.value), str(error.value)
        assert [payload.taken for payload in recorded] == [5, 5, 5, 3, 3, 3]

        minima = tuple(min(samples) for _, samples in window(2))
        assert minima == pytest.approx(
            tuple(ms * 1e-3 for ms in _CI_FALSE_PASS_MS), rel=1e-9
        )
        assert Growth((2, 16, 128), minima, _STEP).verdict == LINEAR

    def test_a_window_does_not_end_on_one_sample(self, monkeypatch):
        """The early exit waits until every size has three samples.

        ``C + n`` with ``C`` 4.5x the work at the smallest size, the middle
        size's first sample (the one that settles its call count) read at
        0.42x. On that one sample per size the floor is three times the
        bound, so a window allowed to end there would fail a linear cost.
        The exit needs a floor of twice the bound, which takes a sample this
        deep; the probe's deepest was 0.53x, and CI read ``t(8n)`` under
        ``t(n)``.
        """
        from tests.wallclock import assert_linear_growth
        from tests.wallclock.growth import (
            DEFAULT_REPETITIONS,
            SUPER_LINEAR,
            Growth,
            growth_bound,
        )

        sizes = (1024, 8192, 65536)
        clean = [(4.5 * 1024 + n) * 50e-9 for n in sizes]
        shapes = (
            (1.0, 1.01, 1.0, 1.02, 1.01),
            (0.42, 1.0, 1.01, 1.0, 1.02),
            (1.0, 1.01, 1.02, 1.0, 1.01),
        )
        window = _shaped(sizes, clean, shapes)
        payload_at, recorded = _replay(monkeypatch, window)

        assert_linear_growth(
            _untimed,
            payload_at,
            small=sizes[0],
            label="a fast first sample",
            max_escalations=0,
        )
        assert [payload.taken for payload in recorded] == [DEFAULT_REPETITIONS] * 3

        first = Growth(sizes, tuple(samples[0] for _, samples in window), _STEP)
        assert first.verdict == SUPER_LINEAR
        assert first.ratio_floor / growth_bound(_STEP) == pytest.approx(3.0, rel=0.01)

    def test_a_window_ends_early_only_at_twice_the_bound(self, monkeypatch):
        """Super-linear is not enough to stop: the floor must be twice the bound.

        ``300 + n**2`` at 2, 16 and 128 reads super-linear on every sample,
        with a floor of 27.5, over the bound (22.6) and under twice it. So the
        window takes all five samples per size before it fails the quadratic.
        CI's false pass replayed above shows the other side: a floor past
        twice the bound ends the window at three.
        """
        from tests.wallclock import assert_linear_growth
        from tests.wallclock.growth import DEFAULT_REPETITIONS, SUPER_LINEAR, Growth

        sizes = (2, 16, 128)
        clean = [300 * 4 + n * n for n in sizes]
        shape = (1.0, 1.01, 1.0, 1.02, 1.01)
        payload_at, recorded = _replay(
            monkeypatch, _shaped(sizes, [cost * 1e-6 for cost in clean], [shape] * 3)
        )

        with pytest.raises(AssertionError, match="is the usual cause"):
            assert_linear_growth(
                _untimed,
                payload_at,
                small=sizes[0],
                label="over the bound, under twice it",
                max_escalations=0,
            )
        assert [payload.taken for payload in recorded] == [DEFAULT_REPETITIONS] * 3

        exact = Growth(sizes, tuple(clean), _STEP)
        assert exact.verdict == SUPER_LINEAR
        assert exact.ratio_floor == pytest.approx(27.46, abs=0.01)

    def test_the_sample_that_settles_the_count_is_one_of_the_five(self, monkeypatch):
        """The calibration sample counts toward the figure.

        The probe's window, with the largest size's samples replaced: the
        calibration sample reads 53.3 ns per unit, the regime the other sizes
        were read in, then one fast round (37.3) and three slow ones (61.3).
        The second-smallest of the five is the calibration sample. Of the
        four rounds alone it would be a slow one.
        """
        from tests.wallclock import assert_linear_growth
        from tests.wallclock.growth import DEFAULT_REPETITIONS

        only_the_first_is_clean = (53.3, 37.3, 61.3, 61.3, 61.3)
        window = _probe_window(
            (_PROBE_PER_UNIT_NS[0], _PROBE_PER_UNIT_NS[1], only_the_first_is_clean)
        )
        payload_at, recorded = _replay(monkeypatch, window)

        growth = assert_linear_growth(
            _untimed,
            payload_at,
            small=_PROBE_SIZES[0],
            label="a clean calibration sample",
            max_escalations=0,
        )
        assert [payload.taken for payload in recorded] == [DEFAULT_REPETITIONS] * 3
        largest_per_unit_ns = growth.seconds[2] / (2000 + _PROBE_SIZES[2]) * 1e9
        assert largest_per_unit_ns == pytest.approx(53.3, rel=1e-9)

    @pytest.mark.parametrize("repetitions", [1, 2])
    def test_fewer_than_three_samples_per_size_are_refused(self, repetitions):
        """The figure is the second-smallest, and the early exit reads three."""
        from tests.wallclock import assert_linear_growth, measure_growth

        def never_built(size):
            raise AssertionError("refused before anything is measured")

        with pytest.raises(ValueError, match="repetitions must be at least 3"):
            measure_growth(_untimed, never_built, small=1, repetitions=repetitions)
        with pytest.raises(ValueError, match="repetitions must be at least 3"):
            assert_linear_growth(
                _untimed,
                never_built,
                small=1,
                label="too few samples",
                repetitions=repetitions,
            )

    def test_three_samples_per_size_are_enough(self, monkeypatch):
        """The positive half: three samples per size measure and decide."""
        from tests.wallclock import assert_linear_growth

        three_each = tuple(samples[:3] for samples in _PROBE_PER_UNIT_NS)
        payload_at, recorded = _replay(monkeypatch, _probe_window(three_each))

        assert_linear_growth(
            _untimed,
            payload_at,
            small=_PROBE_SIZES[0],
            label="three samples per size",
            repetitions=3,
            max_escalations=0,
        )
        assert [payload.taken for payload in recorded] == [3, 3, 3]


# ---- behaviour: the helper, measured


@pytest.mark.performance
class TestTheGrowthHelper:
    """``assert_linear_growth`` is a judge; these hold it to both columns."""

    @pytest.mark.parametrize(
        "fn, payload_at, small",
        [
            (_SCAN, lambda n: " " * n, 4096),
            (_linear, lambda n: "ab" * n, 512),
        ],
        ids=["regex-scan", "python-loop"],
    )
    def test_a_linear_cost_passes(self, fn, payload_at, small):
        from tests.wallclock import assert_linear_growth

        assert_linear_growth(fn, payload_at, small=small, label="linear control")

    @pytest.mark.parametrize(
        "fn, payload_at, small",
        [
            (_BACKTRACKING, lambda n: " " * n, 64),
            (_quadratic, lambda n: "ab" * n, 256),
        ],
        ids=["regex-backtracking", "python-rescan"],
    )
    def test_a_quadratic_cost_fails(self, fn, payload_at, small):
        _assert_failed_as_super_linear(fn, payload_at, small, "quadratic control")

    @pytest.mark.parametrize("fixed", [1000, 2000, 3000])
    def test_a_fixed_cost_does_not_hide_a_quadratic(self, fixed):
        """The review's reproduction. 2000 and 3000 passed 3/3 before."""
        _assert_failed_as_super_linear(
            _fixed_then_quadratic(fixed),
            lambda n: n,
            2,
            f"quadratic after {fixed} fixed iterations",
        )

    @pytest.mark.parametrize("fixed", [1000, 2000, 3000])
    def test_the_same_fixed_cost_on_a_linear_passes(self, fixed):
        """The other column: it escalates until the work shows, then passes.

        From ``small=2``, the quadratic column's and the pre-#1760
        configuration, this control's last window is ``1024, 8192, 65536``,
        and there its fixed cost is still ~1-3x the work at the window's
        smallest size. So the pass side's 20% allowance, charged on
        ``t1 + t2``, takes 31-42% of the first difference with exact figures,
        and #1758's per-size error (``t1`` ~1.5x high relative to ``t2``)
        raised that to 53% and left the ceiling straddling the bound:
        undecided, so refused (#1760).

        Starting at ``_FIXED_COST_LINEAR_SMALL`` puts the top window at
        ``8192, 65536, 524288``, where the replay in ``TestTheGrowthRule``
        decides linear. The bound and both allowances are untouched, and the
        quadratic column above keeps ``small=2``. A false super-linear at an
        early window, and the single odd sample behind both kinds of reading,
        were the helper's: #1781 changed its per-size figure and its gate.
        """
        from tests.wallclock import assert_linear_growth
        from tests.wallclock.growth import DEFAULT_STEP, MAX_ESCALATIONS

        growth = assert_linear_growth(
            _fixed_then_linear(fixed),
            lambda n: n,
            small=_FIXED_COST_LINEAR_SMALL,
            label=f"linear after {fixed} fixed iterations",
        )
        # Escalated at least once: the first window never decides for these
        # fixed costs (total growth under ``min_total_growth``, ~11.5).
        escalated = {
            _FIXED_COST_LINEAR_SMALL * DEFAULT_STEP**k
            for k in range(1, MAX_ESCALATIONS + 1)
        }
        assert growth.sizes[0] in escalated, growth.describe()

    def test_a_call_that_never_shows_its_work_is_refused(self):
        """Miscalibrated, not linear: nothing grew across a 32768x input.

        Passing it would be the hollow guard: a check whose payload is too
        small for the work to show beside the fixed cost would pass a
        quadratic too.
        """
        from tests.wallclock import assert_linear_growth

        with pytest.raises(AssertionError, match="could not decide"):
            assert_linear_growth(
                _fixed_cost_only, lambda n: "ab" * n, small=1, label="refusal"
            )

    def test_the_window_moves_up_until_the_work_shows(self):
        """At 1-64 characters the fixed cost hides the loop; higher it does not.

        This is what keeps a runner whose fixed cost is larger relative to
        the work from being refused or misread: it escalates once more.
        """
        from tests.wallclock import assert_linear_growth

        growth = assert_linear_growth(
            _fixed_cost_then_linear, lambda n: "ab" * n, small=1, label="window"
        )
        # Moved up by whole steps of 8 from 1: the window is one of these.
        assert growth.sizes[0] in {8, 64, 512}, growth.describe()


#: What glibc keeps of a function's copies in a COLD process (#1991), run
#: through ``measure_growth`` in a child so that no earlier test has taught the
#: allocator anything. ``copies_twice`` makes the sshd reader's two copies of a
#: 4 MiB input; the child reports, in MiB, the least heap glibc held after a
#: call at the window's top size (``mallinfo2().arena``: the non-mmapped bytes
#: it has from the kernel), once the first call has grown it. That is the
#: mechanism itself: unsettled, glibc trims the heap back after every call
#: and the next call faults it in again (~1800 pages, ~3-7 ms of system time);
#: settled, it keeps it and the later calls fault nothing. A retained-heap
#: figure rather than a fault count because a fault count needs the kernel to
#: hand out 4 KiB pages: under transparent huge pages it fell under the floor
#: and the first version of this test skipped in 3 of 4 CI executions.
_RETAINED_HEAP_THROUGH_THE_HELPER = """
import ctypes, json, sys
from tests.wallclock.growth import MAX_SETTLE_BYTES, measure_growth

class MallInfo2(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_size_t)
        for name in (
            "arena", "ordblks", "smblks", "hblks", "hblkhd",
            "usmblks", "fsmblks", "uordblks", "fordblks", "keepcost",
        )
    ]

libc = ctypes.CDLL(None)
try:
    libc.mallinfo2.restype = MallInfo2
except AttributeError:  # glibc before 2.33
    print(json.dumps({"unavailable": "mallinfo2 (glibc 2.33)"}))
    sys.exit(0)

top = 4 << 20
retained = []

def copies_twice(text):
    text.lower()[1:]
    if len(text) == top:
        retained.append(libc.mallinfo2().arena)

settle = {
    "cold": None,
    "settled": lambda size: 4 * size,
    "largest": lambda size: MAX_SETTLE_BYTES,
}[sys.argv[1]]
measure_growth(
    copies_twice,
    lambda size: "A" * size,
    small=top // 64,
    max_escalations=0,
    settle_bytes=settle,
)
print(json.dumps({"retained_mib": min(retained[1:]) / 2**20}))
"""

#: What the settle must keep: both copies, which is what makes a call fault
#: nothing. The measured figures are 3.1 MiB cold and 15.6 MiB settled, on
#: glibc 2.43 and 2.39, so both sides are about 2x from this line.
_INPUT_BYTES = 4 << 20
_COPIES_KEPT_MIB = 2 * _INPUT_BYTES / 2**20


def _cannot_check(reason: str):
    """Skip a check the process cannot make, except on CI, where it fails.

    ‼ A positive control that skips is a control that stops guarding without
    anyone seeing it, which is what happened here: its first version skipped
    in 3 of 4 CI executions. CI sets ``CI=true`` on a runner this test was
    written for (Linux, glibc, default ``MALLOC_*``), so there a check that
    cannot be made means the runner changed, and that is red.
    """
    if os.environ.get("CI"):
        pytest.fail(f"CI cannot check the allocator settle: {reason}")
    pytest.skip(reason)


def _retained_heap_mib(*modes: str) -> dict:
    """``{mode: MiB glibc retained}``, one fresh child per mode, run together."""
    if platform.system() != "Linux":
        _cannot_check("the allocator settle is glibc's, on Linux")
    tunables = os.environ.get("GLIBC_TUNABLES", "")
    if "MALLOC_TOP_PAD_" in os.environ or "top_pad" in tunables:
        # Every call already has the pad to land in: nothing to settle, and
        # the cold control reads as retained as the settled run.
        _cannot_check("MALLOC_TOP_PAD_ pads the heap, so there is nothing to settle")
    # The child measures nothing of its own: pytest-cov's subprocess hook
    # would put the coverage tracer's allocations in the figure.
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("COV_CORE_", "COVERAGE_"))
    }
    env["PYTHONPATH"] = str(REPO_ROOT)
    children = {
        mode: subprocess.Popen(
            [sys.executable, "-W", "ignore", "-c", _RETAINED_HEAP_THROUGH_THE_HELPER]
            + [mode],
            cwd=REPO_ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for mode in modes
    }
    retained = {}
    for mode, child in children.items():
        out, err = child.communicate(timeout=120)
        assert child.returncode == 0, err
        reading = json.loads(out.strip().splitlines()[-1])
        if "unavailable" in reading:
            _cannot_check(f"this glibc has no {reading['unavailable']}")
        retained[mode] = reading["retained_mib"]
    return retained


def _thresholds_pinned() -> str:
    """Which environment settings fix glibc's thresholds, for a failure message."""
    pinned = [
        key
        for key in ("MALLOC_TRIM_THRESHOLD_", "MALLOC_MMAP_THRESHOLD_")
        if key in os.environ
    ]
    if "GLIBC_TUNABLES" in os.environ:
        pinned.append(f"GLIBC_TUNABLES={os.environ['GLIBC_TUNABLES']}")
    return ", ".join(pinned) or "none set in the environment"


class TestTheAllocatorSettle:
    """``settle_bytes``: first-touch page faults are not growth (#1991)."""

    @staticmethod
    def _recorded(monkeypatch, *, decides_from: int):
        """Replace the window and the settle with recorders: no timing at all.

        A window reads as undecided until its smallest size reaches
        ``decides_from`` and as linear from there, so the call escalates up
        to it and the order of ``settle``/``window`` events is the whole story.
        """
        from tests.wallclock import growth as growth_module

        events: List[tuple] = []

        def window(fn, payload_at, small, step, repetitions):
            events.append(("window", small))
            sizes = (small, small * step, small * step * step)
            if small >= decides_from:
                seconds = (1.0, 1.0 + (step - 1.0), 1.0 + (step**2 - 1.0))  # linear
            else:
                seconds = (1.0, 1.0, 1.0)  # all fixed cost: undecided
            return growth_module.Growth(sizes=sizes, seconds=seconds, step=step)

        monkeypatch.setattr(growth_module, "_measure_window", window)
        monkeypatch.setattr(
            growth_module, "_settle_allocator", lambda n: events.append(("settle", n))
        )
        return events

    @staticmethod
    def _judge(**settle):
        from tests.wallclock import assert_linear_growth

        return assert_linear_growth(
            _untimed, lambda size: size, small=2, label="settle", **settle
        )

    def test_the_default_settles_nothing(self, monkeypatch):
        """Every other caller measures as it did before the keyword existed."""
        import inspect

        from tests.wallclock import assert_linear_growth, measure_growth

        for function in (measure_growth, assert_linear_growth):
            default = inspect.signature(function).parameters["settle_bytes"].default
            assert default is None, function

        events = self._recorded(monkeypatch, decides_from=1024)
        self._judge()
        assert events == [("window", small) for small in (2, 16, 128, 1024)], events

    def test_it_settles_before_each_window_that_reaches_a_new_maximum(
        self, monkeypatch
    ):
        events = self._recorded(monkeypatch, decides_from=1024)
        self._judge(settle_bytes=lambda top: 3 * top)
        # Tops 128, 1024, 8192, 65536: each settled for, before its window.
        assert events == [
            ("settle", 384),
            ("window", 2),
            ("settle", 3072),
            ("window", 16),
            ("settle", 24576),
            ("window", 128),
            ("settle", 196608),
            ("window", 1024),
        ], events

        events.clear()
        self._judge(settle_bytes=lambda top: 1000)
        assert events.count(("settle", 1000)) == 1, events  # no new maximum after it

    def test_a_request_the_allocator_cannot_learn_from_is_refused_up_front(
        self, monkeypatch
    ):
        """Refused for the last window the call can reach, before the first
        runs, and never clamped: a clamped settle does nothing and the
        refusal it was meant to prevent comes back unexplained."""
        from tests.wallclock.growth import MAX_SETTLE_BYTES

        events = self._recorded(monkeypatch, decides_from=1024)
        last_top = 2 * 8**5

        with pytest.raises(ValueError, match=str(MAX_SETTLE_BYTES + 1)):
            self._judge(
                settle_bytes=lambda top: MAX_SETTLE_BYTES + 1 if top == last_top else 1
            )
        assert events == [], events

        self._judge(settle_bytes=lambda top: MAX_SETTLE_BYTES)
        assert ("settle", MAX_SETTLE_BYTES) in events, events

    def test_settling_keeps_the_heap_a_cold_process_gives_back(self):
        """Through the helper, in two fresh processes: cold, glibc hands the
        heap back after every call on a 4 MiB input (~3 MiB kept); settled, it
        keeps both copies (~15.6 MiB) and a call faults nothing.

        The cold figure is the positive control: a cold child that already
        keeps the copies means the mechanism is not what this thinks it is,
        and that fails rather than passes. This skips only where the pad makes
        the control meaningless (``MALLOC_TOP_PAD_``), and fails where the
        thresholds cannot move (``MALLOC_TRIM_THRESHOLD_``,
        ``MALLOC_MMAP_THRESHOLD_``, ``GLIBC_TUNABLES``): there ``settle_bytes``
        cannot work and the growth checks that rely on it are cold again.
        Mutants: the block removed, or clamped to 1 MiB, keep the cold figure.
        """
        heap = _retained_heap_mib("cold", "settled")
        assert heap["cold"] < _COPIES_KEPT_MIB, (
            f"the control failed: a cold process already keeps {heap['cold']:.1f} "
            f"MiB, so there is nothing to tell a settle from (thresholds pinned "
            f"by: {_thresholds_pinned()})"
        )
        assert heap["settled"] >= _COPIES_KEPT_MIB, (
            f"settle_bytes did not make glibc keep the heap: {heap['settled']:.1f} "
            f"MiB retained against {heap['cold']:.1f} cold, wanted at least "
            f"{_COPIES_KEPT_MIB:.1f}. The block is not raising the thresholds "
            f"(pinned by: {_thresholds_pinned()})"
        )

    def test_the_largest_request_the_helper_accepts_still_settles(self):
        """Exactly ``MAX_SETTLE_BYTES``, in a fresh process, still makes glibc
        keep the heap. The limit is a number glibc decides (it learns only from
        a freed block of at most 32 MiB), and the symbol alone pins nothing: a
        limit of 1 GiB passed every test that used the symbol and retained the
        cold figure here.
        """
        heap = _retained_heap_mib("cold", "largest")
        assert heap["cold"] < _COPIES_KEPT_MIB, heap
        assert heap["largest"] >= _COPIES_KEPT_MIB, (
            f"MAX_SETTLE_BYTES settled nothing: glibc kept {heap['largest']:.1f} "
            f"MiB, the cold figure is {heap['cold']:.1f}. It is over what glibc "
            f"learns from, or the thresholds are pinned ({_thresholds_pinned()})"
        )


class TestTheUndecidedRepeat:
    """``undecided_repeats``: an undecided window is measured again (#2723).

    For a call whose window may not move up, its top size being the input's
    bound. The window is replayed, so nothing is timed.
    """

    #: Per-call seconds at the three sizes, by the verdict they read as.
    READINGS = {
        "undecided": (1.0, 1.0, 1.0),  # all fixed cost
        "linear": (1.0, 8.0, 64.0),
        "super-linear": (1.0, 64.0, 4096.0),
    }

    @classmethod
    def _replayed(cls, monkeypatch, *readings: str) -> List[int]:
        """Replace the window with ``readings`` in order; record each window."""
        from tests.wallclock import growth as growth_module

        windows: List[int] = []
        queue = list(readings)

        def window(fn, payload_at, small, step, repetitions):
            windows.append(small)
            seconds = cls.READINGS[queue.pop(0)]
            sizes = (small, small * step, small * step * step)
            return growth_module.Growth(sizes=sizes, seconds=seconds, step=step)

        monkeypatch.setattr(growth_module, "_measure_window", window)
        return windows

    @staticmethod
    def _judge(**kwargs):
        from tests.wallclock import assert_linear_growth

        return assert_linear_growth(
            _untimed, lambda size: size, small=2, label="repeat", **kwargs
        )

    def test_the_default_measures_each_window_once(self, monkeypatch):
        windows = self._replayed(monkeypatch, "undecided", "linear")
        with pytest.raises(AssertionError, match="could not decide"):
            self._judge(max_escalations=0)
        assert windows == [2]

    def test_an_undecided_window_then_a_linear_one_passes(self, monkeypatch):
        windows = self._replayed(monkeypatch, "undecided", "linear")
        self._judge(max_escalations=0, undecided_repeats=2)
        assert windows == [2, 2]

    def test_a_super_linear_window_fails_with_no_repeat(self, monkeypatch):
        windows = self._replayed(monkeypatch, "super-linear", "linear")
        with pytest.raises(AssertionError, match="usual cause"):
            self._judge(max_escalations=0, undecided_repeats=2)
        assert windows == [2]

    def test_repeats_come_before_the_window_moves_up(self, monkeypatch):
        windows = self._replayed(monkeypatch, "undecided", "undecided", "linear")
        self._judge(max_escalations=1, undecided_repeats=1)
        assert windows == [2, 2, 16]

    def test_both_entry_points_measure_each_window_once_by_default(self, monkeypatch):
        """``measure_growth``'s own default, not only the one the judge passes."""
        from tests.wallclock import measure_growth
        from tests.wallclock.growth import LINEAR

        readings = ("undecided", "linear") * 2
        windows = self._replayed(monkeypatch, *readings)
        growth = measure_growth(_untimed, lambda size: size, small=2)
        assert windows == [2, 16]
        assert growth.verdict == LINEAR
        self._judge()
        assert windows == [2, 16, 2, 16]

    def test_a_negative_repeat_count_is_refused(self, monkeypatch):
        from tests.wallclock import measure_growth

        windows = self._replayed(monkeypatch, "linear")
        with pytest.raises(ValueError, match="undecided_repeats"):
            measure_growth(_untimed, lambda size: size, small=2, undecided_repeats=-1)
        with pytest.raises(ValueError, match="undecided_repeats"):
            self._judge(undecided_repeats=-1)
        assert windows == []


# ------------------------------------------------------------ the workflow
#
# ‼ These conditions must be EVALUATED, never matched as substrings. The
# first version of this guard asserted `"schedule" in condition`, and
# `"schedule"` is a substring of `!= 'schedule'` exactly as much as of
# `== 'schedule'` — so inverting the nightly job's condition, which would
# run the absolute targets on every pull request and reinstate the flake
# #908 exists to remove, left the suite green. The sibling job's condition
# at the top of the same file is literally `github.event_name !=
# 'schedule' && ...`, which is how easy it is to have the string and the
# wrong side of the comparison at once.


class _ExpressionError(AssertionError):
    """The workflow uses a construct this evaluator was not taught."""


def _tokenize(expression: str) -> List[str]:
    tokens: List[str] = []
    i = 0
    while i < len(expression):
        ch = expression[i]
        if ch.isspace():
            i += 1
        elif expression.startswith(("==", "!=", "&&", "||"), i):
            tokens.append(expression[i : i + 2])
            i += 2
        elif ch in "!()":
            tokens.append(ch)
            i += 1
        elif ch == "'":
            end = expression.find("'", i + 1)
            if end < 0:
                raise _ExpressionError(f"unterminated string in {expression!r}")
            tokens.append(expression[i : end + 1])
            i = end + 1
        elif ch.isalnum() or ch in "_.":
            j = i
            while j < len(expression) and (
                expression[j].isalnum() or expression[j] in "_."
            ):
                j += 1
            tokens.append(expression[i:j])
            i = j
        else:
            raise _ExpressionError(f"unexpected {ch!r} in {expression!r}")
    return tokens


def _truthy(value) -> bool:
    """GitHub's coercion: null, false, 0 and the empty string are false."""
    return bool(value)


def evaluate_condition(expression, *, event_name: str, inputs: dict) -> bool:
    """Evaluate the subset of GitHub's expression syntax these jobs use.

    Deliberately narrow: anything it was not taught — a function call such
    as ``always()``, an unknown context — raises rather than guessing, so a
    condition that outgrows this evaluator fails loudly instead of being
    quietly waved through. A missing ``if:`` means the job always runs.
    """
    if expression is None:
        return True
    tokens = _tokenize(str(expression))
    pos = 0

    def peek():
        return tokens[pos] if pos < len(tokens) else None

    def take():
        nonlocal pos
        token = tokens[pos]
        pos += 1
        return token

    def primary():
        token = take()
        if token == "(":
            value = or_expr()
            if peek() != ")":
                raise _ExpressionError(f"missing ')' in {expression!r}")
            take()
            return value
        if token.startswith("'"):
            return token[1:-1]
        if token == "github.event_name":
            return event_name
        if token.startswith("inputs."):
            return inputs.get(token[len("inputs.") :])
        if token in ("true", "false"):
            return token == "true"
        raise _ExpressionError(f"unsupported term {token!r} in {expression!r}")

    def unary():
        if peek() == "!":
            take()
            return not _truthy(unary())
        return primary()

    def comparison():
        left = unary()
        if peek() in ("==", "!="):
            operator = take()
            right = unary()
            return (left == right) if operator == "==" else (left != right)
        return left

    def and_expr():
        value = comparison()
        while peek() == "&&":
            take()
            right = comparison()
            value = right if _truthy(value) else value
        return value

    def or_expr():
        value = and_expr()
        while peek() == "||":
            take()
            right = and_expr()
            value = value if _truthy(value) else right
        return value

    result = or_expr()
    if pos != len(tokens):
        raise _ExpressionError(f"trailing tokens in {expression!r}")
    return _truthy(result)


#: Every event shape this workflow can be reached by, and which of the two
#: jobs must run on it. Naming the job rather than counting is deliberate:
#: "exactly one runs" is also satisfied by swapping them.
EVENT_SHAPES = [
    ("pull_request", {}, "benchmarks"),
    ("push", {}, "benchmarks"),
    ("schedule", {}, "nightly-absolute"),
    (
        "workflow_dispatch",
        {"absolute_targets": False, "run_full_suite": False},
        "benchmarks",
    ),
    (
        "workflow_dispatch",
        {"absolute_targets": True, "run_full_suite": False},
        "nightly-absolute",
    ),
]

PAIR = ("benchmarks", "nightly-absolute")

#: The jobs that run the whole tree for ci-cd.yml's two required suites (Test
#: PostgreSQL selects only ``-m postgres``, Test Packaging only
#: tests/installation/). Since the suites were split, the slice jobs run the
#: pytest commands; the required checks are their aggregates, which run none.
#: No wall-clock test may run in them: its verdict is the runner's (#2090).
REQUIRED_PYTEST_JOBS = ("test-standalone-slice", "test-cloud-slice")


def _pytest_invocations(run: str) -> List[List[str]]:
    """Every ``pytest`` command in a step's ``run`` script, as its argv.

    Comment lines go, backslash continuations are joined, a line that starts
    with ``pytest`` is split as the shell splits it, and a pipe ends it.
    """
    lines = [line for line in run.splitlines() if not line.lstrip().startswith("#")]
    commands = []
    for line in "\n".join(lines).replace("\\\n", " ").splitlines():
        if line.split()[:1] == ["pytest"]:
            argv = shlex.split(line, comments=True)
            commands.append(argv[: argv.index("|")] if "|" in argv else argv)
    return commands


def _selects(argv: List[str], marks: set) -> bool:
    """Whether the command's ``-m`` keeps an item carrying ``marks``.

    Evaluated by pytest's own expression engine, never matched as text:
    ``"not performance"`` contains ``"performance"``. The last ``-m`` wins, as
    on pytest's command line; with none, every item is kept. (The ``real_llm``
    lane is deselected by a collection hook, not by ``-m``.)
    """
    flags = [i for i, arg in enumerate(argv) if arg == "-m"]
    if not flags:
        return True
    expression = Expression.compile(argv[flags[-1] + 1])
    return expression.evaluate(lambda name, **_kwargs: name in marks)


class TestTheConditionEvaluator:
    """The detector's own correctness, before it is trusted with the pair.

    A guard built on an evaluator is only as good as the evaluator, and
    this one exists precisely because the obvious cheap check was wrong.
    """

    @pytest.mark.parametrize(
        "expression,event,inputs,expected",
        [
            # The pair the substring check could not tell apart.
            ("github.event_name == 'schedule'", "schedule", {}, True),
            ("github.event_name != 'schedule'", "schedule", {}, False),
            ("github.event_name == 'schedule'", "pull_request", {}, False),
            ("github.event_name != 'schedule'", "pull_request", {}, True),
            # Absent inputs are falsy, which is what a push looks like.
            ("inputs.absolute_targets", "push", {}, False),
            ("!inputs.absolute_targets", "push", {}, True),
            (
                "inputs.absolute_targets",
                "workflow_dispatch",
                {"absolute_targets": True},
                True,
            ),
            (
                "!inputs.absolute_targets",
                "workflow_dispatch",
                {"absolute_targets": True},
                False,
            ),
            # Precedence and short-circuiting.
            (
                "github.event_name != 'schedule' && !inputs.absolute_targets",
                "schedule",
                {},
                False,
            ),
            (
                "github.event_name != 'schedule' && !inputs.absolute_targets",
                "pull_request",
                {},
                True,
            ),
            (
                "github.event_name == 'schedule' || inputs.absolute_targets",
                "pull_request",
                {},
                False,
            ),
            (
                "github.event_name == 'schedule' || inputs.absolute_targets",
                "schedule",
                {},
                True,
            ),
            # No condition at all means the job runs.
            (None, "pull_request", {}, True),
        ],
    )
    def test_known_expressions(self, expression, event, inputs, expected):
        assert (
            evaluate_condition(expression, event_name=event, inputs=inputs) is expected
        )

    @pytest.mark.parametrize(
        "expression",
        ["always()", "success() && true", "github.ref == 'refs/heads/main'", "1 +"],
    )
    def test_it_refuses_what_it_was_not_taught(self, expression):
        # Fail loudly, never fail open: replacing a condition with
        # `always()` must break this guard rather than slip past it.
        with pytest.raises(AssertionError):
            evaluate_condition(expression, event_name="push", inputs={})


class TestWorkflowWiring:
    """The calibrated and absolute runs must both exist, on opposite events.

    The scheme has two halves and each is useless alone: a calibrated run
    that never checks wall-clock stops measuring the product target, and an
    absolute run on a pull request is the flake #908 is about. So the
    property is two-sided — on every event shape exactly one of the pair
    runs, and it is the right one. Pinning only the nightly job's condition
    is not a property at all: replacing the other one with `always()` would
    satisfy it.
    """

    @staticmethod
    def _workflow() -> dict:
        return yaml.safe_load(WORKFLOW.read_text())

    def _condition(self, job: str):
        jobs = self._workflow()["jobs"]
        assert job in jobs, f"{job} is gone from the workflow"
        return jobs[job].get("if")

    def test_the_pull_request_job_does_not_set_absolute_mode(self):
        job = self._workflow()["jobs"]["benchmarks"]
        for step in job["steps"]:
            assert calibration.ABSOLUTE_MODE_ENV not in (step.get("env") or {})

    def test_a_nightly_job_runs_the_absolute_targets(self):
        job = self._workflow()["jobs"]["nightly-absolute"]
        envs = [step.get("env") or {} for step in job["steps"]]
        assert any(
            env.get(calibration.ABSOLUTE_MODE_ENV) in ("1", 1, "true", True)
            for env in envs
        ), ("the nightly job must set " + calibration.ABSOLUTE_MODE_ENV)

    @pytest.mark.parametrize("directory", GUARDED_DIRS, ids=lambda d: d.name)
    def test_every_product_target_is_asserted_somewhere(self, directory):
        """‼ A product target nothing runs is a number, not a check.

        `asserted_target` picks `product_target` only under
        `FM_BENCHMARK_ABSOLUTE`, and the only job that sets it ran
        `pytest tests/benchmarks/ -m benchmark`. `tests/performance/` is
        not marked `benchmark`, so none of its rows was ever asserted —
        every `product_target` there was inert, and
        `test_typical_api_request_overhead`'s real `logging_overhead <
        0.05` had been deleted rather than relocated (#1557 review).

        So the property is per DIRECTORY, not per job: some step of the
        absolute job has to select each guarded tree.
        """
        job = self._workflow()["jobs"]["nightly-absolute"]
        selecting = [
            step
            for step in job["steps"]
            if calibration.ABSOLUTE_MODE_ENV in (step.get("env") or {})
            and directory.name in (step.get("run") or "")
        ]
        assert selecting, (
            f"no step of nightly-absolute runs tests/{directory.name}/ under "
            f"{calibration.ABSOLUTE_MODE_ENV}, so every product_target in "
            f"tests/{directory.name}/budgets.py is asserted by nothing"
        )

    def test_the_absolute_step_for_performance_does_not_filter_it_away(self):
        """`-m benchmark` would select nothing in `tests/performance/`."""
        job = self._workflow()["jobs"]["nightly-absolute"]
        for step in job["steps"]:
            run = step.get("run") or ""
            if "tests/performance/" in run:
                assert "-m benchmark" not in run, (
                    "tests/performance/ carries no benchmark marker; "
                    "`-m benchmark` would deselect all of it and the step "
                    "would pass having run nothing"
                )

    @pytest.mark.parametrize(
        "event,inputs,expected", EVENT_SHAPES, ids=lambda v: str(v)[:40]
    )
    def test_exactly_one_of_the_pair_runs_and_it_is_the_right_one(
        self, event, inputs, expected
    ):
        running = [
            job
            for job in PAIR
            if evaluate_condition(self._condition(job), event_name=event, inputs=inputs)
        ]
        assert running == [expected], (
            f"on {event} with inputs {inputs}, expected only {expected!r} "
            f"to run, got {running}"
        )

    def test_the_absolute_targets_never_gate_a_pull_request(self):
        # The single most important consequence, asserted on its own so a
        # failure names it: an absolute run on a pull request is #908.
        assert not evaluate_condition(
            self._condition("nightly-absolute"),
            event_name="pull_request",
            inputs={},
        )

    def test_the_schedule_is_nightly(self):
        # `on` parses as the boolean True under YAML 1.1.
        workflow = self._workflow()
        triggers = workflow.get("on") or workflow[True]
        crons = [entry["cron"] for entry in triggers["schedule"]]
        assert crons == ["0 2 * * *"], crons

    @pytest.mark.parametrize("job_id", REQUIRED_PYTEST_JOBS)
    def test_a_required_job_runs_no_wall_clock_test(self, job_id):
        """#2090, the required half: both jobs deselect ``performance``.

        The control: an item without the marker is still selected, so an
        expression that deselects everything does not pass. ``--ignore``
        keeps a new module in ``tests/performance/`` out before it is marked.
        """
        job = yaml.safe_load(CI_WORKFLOW.read_text())["jobs"][job_id]
        commands = [
            argv
            for step in job["steps"]
            for argv in _pytest_invocations(step.get("run") or "")
        ]
        assert commands, f"{job_id} runs no pytest command"
        for argv in commands:
            assert not _selects(argv, {"unit", "performance"}), argv
            assert _selects(argv, {"unit"}), argv
            assert "--ignore=tests/performance" in argv, argv

    def test_the_per_pr_job_runs_and_records_every_wall_clock_test(self):
        """#2090, the other half: what the required jobs drop runs per PR.

        Some step of the ``benchmarks`` job runs the whole tree with an
        expression that keeps ``performance``, drops nothing by ``-k``,
        ``--ignore*`` or ``--deselect`` (``--ignore=tests/unit`` alone drops
        the growth checks), and records rows under a profile ``--propose`` reads.
        """
        job = self._workflow()["jobs"]["benchmarks"]
        recording = [
            argv
            for step in job["steps"]
            if (step.get("env") or {}).get(PROFILE_ENV) in PROPOSE_PROFILES
            and RECORD_ENV in step["env"]
            for argv in _pytest_invocations(step.get("run") or "")
            if _selects(argv, {"performance"})
            and {"tests", "tests/"} & set(argv)
            and not any(a.startswith(("-k", "--ignore", "--deselect")) for a in argv)
        ]
        assert recording, (
            "no step of the benchmarks job runs `pytest tests/` selecting "
            f"`performance` with {RECORD_ENV} set"
        )


def test_absolute_env_var_is_not_set_in_this_process():
    """Guard for the file itself: a stray export would make it vacuous."""
    assert calibration.ABSOLUTE_MODE_ENV not in os.environ
