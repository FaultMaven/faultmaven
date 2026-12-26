"""Stage B5's acceptance gate (plan 7 §7): the whole finder, on every
readable grammar row.

Every untagged row of the issue, review and corpus tiers passes. A tagged one
(a named limit) is scored and listed, never counted as passed; the limits
that fail are pinned by id, so one more, or one fewer, shows here. No row of
any tier that passed at B4 (``rows/passed_b4.txt``) fails, unless it is
tagged. A cost row is judged by the time gate (``timegate.py``), and the
blind and planted tiers by their floors (``floors.py``), not here.
"""

from __future__ import annotations

import functools

import pytest

from tests.eval.redaction_acceptance import rowset, score
from tests.eval.redaction_acceptance.engines import load

pytestmark = pytest.mark.unit

PASSED_B4 = rowset.ROWS_DIR / "passed_b4.txt"
#: The tagged rows that fail, each by its named limit.
FAILING_LIMITS: frozenset[str] = frozenset(
    {
        "3178-ibm-iam-0",
        "3201-32",
        "3201-33",
        "3201-46",
        "3201-47",
        "3260-16",
        "3276-17",
        "3276-34",
        "3291-6",
        "3291-8",
        "3303-18",
        "3303-19",
        "3303-20",
        "3303-27",
        "3303-32",
        "3303-33",
        "3303-37",
        "3303-39",
        "3303-40",
        "3303-41",
        "3311-12",
        "C-1980neg-210",
        "C-1980neg-256",
        "I-3498-26",
        "I-3498-27",
        "I-3514-con-53",
        "b3-review-l4-1",
        "b3-review-l4-2",
        "b3-review-l4-3",
        "b3-review-m4-4",
        "e-lim-1",
        "e-lim-2",
        "e-lim-3",
        "e-lim-4",
        "e-lim-5",
        "e-lim-6",
        "e-lim-7",
        "e-lim-8",
        "e-lim-9",
        "e-lim-10",
        "e-lim-12",
        "b4-r4-m5-lim-1",
        "b4-r4-m5-lim-2",
        "b4-r4-m7-lim-1",
        "b4-r5-m4-lim-1",
        "b4-r5-m4-lim-2",
        "b4-r5-q1-lim-1",
        "b4-r5-q2-lim-1",
        "b4-r5-q3-lim-1",
        "b4-r5-w2-lim-1",
        "b4-r5-w2-lim-2",
        "b4-r7-a5-lim-1",
        "b4-r7-a5-lim-2",
        "b5-lim-1",
        "b5-lim-2",
        "b6-lim-1",
        "c-aws-bare-1",
        "c-body-lim-1",
        "c-body-lim-2",
        "c-body-lim-3",
        "c-pair-lim-1",
        "b6-lim-10",
        "b6-lim-11",
        "b6-lim-2",
        "b6-lim-3",
        "b6-lim-4",
        "b6-lim-6",
        "b6-lim-7",
        "b6-lim-8",
        "b6-lim-9",
        "pr3499-ruling-d1-3",
        "pr3499-ruling-d1-4",
        "pr3510-d2-8-1",
        "pr3510-r1-6-3",
        "pr3518-r1-2-5",
        "pr3520-F7-1",
    }
)


@functools.cache
def _verdicts() -> dict[str, tuple[bool, str]]:
    rows = [
        r
        for r in rowset.load()
        if r.consumer == "grammar" and r.kind != "cost" and r.text
    ]
    return {
        x["id"]: (x["ok"] is True, x["why"]) for x in score.score(load("secrets"), rows)
    }


@functools.cache
def _rows() -> dict[str, rowset.Row]:
    return {r.id: r for r in rowset.load()}


def test_every_untagged_readable_row_passes():
    failed = {
        i: why
        for i, (ok, why) in _verdicts().items()
        if not ok and _rows()[i].tier != "blind" and not _rows()[i].tag
    }
    assert failed == {}


def test_the_failing_named_limits_are_these():
    failing = {i for i, (ok, _) in _verdicts().items() if not ok and _rows()[i].tag}
    assert failing == FAILING_LIMITS
    for i in failing:
        assert _rows()[i].tag.get("limit") and _rows()[i].tag.get("why"), i


def test_no_row_that_passed_at_b4_fails():
    # By count for the blind tier's: its rows are never printed here.
    lost = [
        i
        for i in PASSED_B4.read_text().split()
        if not _verdicts()[i][0] and not _rows()[i].tag
    ]
    readable = [i for i in lost if _rows()[i].tier != "blind"]
    assert (readable, len(lost)) == ([], 0)
