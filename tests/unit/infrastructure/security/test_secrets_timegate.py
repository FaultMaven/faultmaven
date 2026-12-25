"""The time gate's reading: paired with the control, one verdict."""

import pytest

from tests.eval.redaction_acceptance import timegate
from tests.eval.redaction_acceptance.engines import Engine

pytestmark = pytest.mark.unit

KINDS = {"a": "stored", "a2": "stored", "b": "stored", "c": "cost", "m": "one_mb"}
REFERENCE = {"a": 0.3, "a2": 0.3, "b": 1.0, "c": 1.2, "m": 900.0}


def _run(slower: dict[str, float] | None = None, box: float = 1.0) -> dict:
    """Timings of an engine ``slower`` than the control by text, on a box
    that is ``box`` times slower than when the reference was frozen."""
    kb = {"m": 1024.0}
    return {
        i: dict(
            kind=kind,
            kb=kb.get(i, 1.0),
            control=REFERENCE[i] * box,
            engine=REFERENCE[i] * box * (slower or {}).get(i, 1.0),
        )
        for i, kind in KINDS.items()
    }


def test_a_slow_box_does_not_decide_the_verdict():
    out = timegate.judge(_run(box=3.0), REFERENCE)
    assert out["verdict"] == "pass"
    assert out["figures"]["p99"]["raw"] == 3.0  # and shows beside it


@pytest.mark.parametrize("text, ratio", [("b", 1.06), ("c", 1.11), ("m", 1.11)])
def test_a_slowdown_past_the_regression_line_is_a_miss(text, ratio):
    assert timegate.judge(_run({text: ratio}), REFERENCE)["verdict"] == "miss"


@pytest.mark.parametrize("text, ratio", [("b", 1.04), ("c", 1.09), ("m", 1.09)])
def test_a_slowdown_under_the_line_passes(text, ratio):
    assert timegate.judge(_run({text: ratio}), REFERENCE)["verdict"] == "pass"


def test_the_absolute_limits_hold_whatever_the_control_takes():
    reference = REFERENCE | {"b": 2.1}
    timings = _run() | {"b": dict(kind="stored", kb=1.0, control=2.1, engine=2.1)}
    assert timegate.judge(timings, reference)["misses"] == [
        "p99 : 2.100 over the limit 2.0"
    ]


def test_a_text_takes_its_run_of_median_ratio():
    runs = [_run({"b": 5.0}), _run(), _run({"b": 1.01}, box=2.0)]
    assert timegate.judge(timegate.median_run(runs), REFERENCE)["verdict"] == "pass"


def test_a_reference_over_other_texts_is_refused():
    with pytest.raises(ValueError):
        timegate.judge(_run(), {"a": 0.3})


def test_a_slower_engine_reads_slower():
    def work(n):
        return lambda text: [sum(range(n))] and []

    slow, fast = (Engine(str(n), work(n), lambda t, m: t) for n in (60_000, 20_000))
    got = timegate.time_pair(slow, fast, [("stored", "a", "x")])["a"]
    assert got["engine"] > 2 * got["control"]
