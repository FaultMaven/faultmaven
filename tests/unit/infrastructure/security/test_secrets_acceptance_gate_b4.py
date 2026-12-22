"""Stage B4's acceptance gate (plan 7 §7): the line reader (LN: keyed
lines, SQL, XML and code forms, the scalars and comments a region lends it)
and rule 3a, on the rows of their part, and every property on the engine as
built.

The gate rows are the grammar rows whose parts include LN and lie within
what B1-B4 build. Every untagged one must pass; a tagged one (a named limit)
is scored and listed, never counted as passed; a cost row is judged by the
time gate (``timegate.py``), not here. No row that passed at B3
(``rows/passed_b3.txt``) fails, unless it is tagged. A pass here discharges
no row: B5 re-runs every row on the whole engine.
"""

from __future__ import annotations

import functools

import pytest

from tests.eval.redaction_acceptance import properties, rowset, score
from tests.eval.redaction_acceptance.engines import Engine, load

pytestmark = pytest.mark.unit

BUILT = {"LN"}
WITHIN = BUILT | {"MK", "SH", "NW", "BD", "S", "KY", "VL", "ST"}
PASSED_B3 = rowset.ROWS_DIR / "passed_b3.txt"

#: The untagged gate rows, by id: the gate is pinned, so a row re-parted or
#: tagged out of it shows here.
GATE = frozenset(
    {
        "b5-p1-1",
        "b5-p1-2",
        "b5-p2-1",
        "b5-p2-2",
        "b5-p2-3",
        "b5-p3-1",
        "b5-p3-2",
        "b5-p4-1",
        "b4-r4-l1-lim-1",
        "pr3518-r1-2-1",
        "b4-r7-n1-1",
        "b4-r7-n1-2",
        "b4-r7-n1-4",
        "b4-r7-n1-3",
        "b4-r7-i3-3",
        "b4-r7-i1-1",
        "b4-r7-i1-2",
        "b4-r7-i2-1",
        "b4-r7-i2-2",
        "b4-r7-i3-1",
        "b4-r7-i3-2",
        "b4-r7-i4-1",
        "b4-r7-i5-1",
        "b4-r7-i5-2",
        "b4-r6-2-1",
        "b4-r6-2-2",
        "b4-r6-2-3",
        "b4-r6-3-1",
        "b4-r6-3-2",
        "b4-r6-3-3",
        "b4-r6-4-1",
        "b4-r6-4-2",
        "b4-r6-4-3",
        "b4-r6-5-1",
        "b4-r6-5-2",
        "b4-r6-6-1",
        "b4-r6-6-2",
        "b4-r6-6-3",
        "b4-r6-6-4",
        "b4-r6-6-5",
        "b4-r6-7-1",
        "b4-r6-7-2",
        "b4-r6-7-3",
        "b4-r6-7-4",
        "b4-r6-7-5",
        "b4-r5-d1-1",
        "b4-r5-d1-2",
        "b4-r5-h2-1",
        "b4-r5-h3-1",
        "b4-r5-h3-2",
        "b4-r5-h3-3",
        "b4-r5-h3-4",
        "b4-r5-h3-5",
        "b4-r5-h7-1",
        "b4-r5-h8-1",
        "b4-r5-h8-2",
        "b4-r5-h8-3",
        "b4-r5-h8-4",
        "b4-r5-h8-5",
        "b4-r5-h8-6",
        "b4-r5-k1-1",
        "b4-r5-k1-2",
        "b4-r5-k1-3",
        "b4-r5-m3-1",
        "b4-r5-m4-1",
        "b4-r5-m4-2",
        "b4-r5-m4-3",
        "b4-r5-m4-4",
        "b4-r5-q1-1",
        "b4-r5-q1-2",
        "b4-r5-q1-3",
        "b4-r5-q1-4",
        "b4-r5-q1-5",
        "b4-r5-q2-1",
        "b4-r5-w1-1",
        "b4-r5-w1-2",
        "b4-r5-w1-3",
        "b4-r5-w2-1",
        "b4-r5-w2-2",
        "b4-r5-w2-3",
        "b4-r5-w2-4",
        "b4-r5-w2-5",
        "b4-r5-w2-6",
        "3174-1",
        "3174-10",
        "3174-11",
        "3174-2",
        "3174-3",
        "3174-6",
        "3229-1",
        "3229-10",
        "3229-11",
        "3229-12",
        "3229-2",
        "3229-3",
        "3229-4",
        "3229-5",
        "3229-6",
        "3229-7",
        "3229-8",
        "3229-9",
        "3231-1",
        "3231-10",
        "3231-11",
        "3231-12",
        "3231-13",
        "3231-14",
        "3231-15",
        "3231-16",
        "3231-17",
        "3231-18",
        "3231-19",
        "3231-2",
        "3231-20",
        "3231-21",
        "3231-22",
        "3231-23",
        "3231-24",
        "3231-3",
        "3231-4",
        "3231-5",
        "3231-6",
        "3231-7",
        "3231-8",
        "3231-9",
        "3257-1",
        "3257-2",
        "3260-25",
        "3260-5",
        "3260-6",
        "3260-9",
        "3303-34",
        "3303-35",
        "3303-36",
        "3311-1",
        "3311-10",
        "3311-11",
        "3311-13",
        "3311-14",
        "3311-2",
        "3311-3",
        "3311-4",
        "3311-5",
        "3311-6",
        "3311-8",
        "3311-9",
        "I-3492-16",
        "I-3492-17",
        "I-3492-18",
        "I-3492-con-19",
        "I-3492-con-20",
        "I-3492-con-21",
        "I-3495-22",
        "I-3495-23",
        "I-3495-24",
        "I-3503-30",
        "I-3503-31",
        "I-3504-33",
        "I-3506-36",
        "I-3506-37",
        "I-3506-38",
        "I-3507-39",
        "I-3507-40",
        "I-3507-41",
        "I-3511-45",
        "I-3511-46",
        "I-3514-con-52",
        "I-3514-con-55",
        "I-3514-con-56",
        "I-3514-ctl-51",
        "I-3514-ctl-54",
        "I-over-3509-4",
        "b3-review-l3-1",
        "b3-review-r3b-1",
        "b4-design-cs-1",
        "b4-design-env-1",
        "b4-design-g2-1",
        "b4-design-g2-2",
        "b4-design-g2-3",
        "b4-design-g2-4",
        "b4-r4-h2-1",
        "b4-r4-h2-2",
        "b4-r4-h2-3",
        "b4-r4-h2-4",
        "b4-r4-l1-1",
        "b4-r4-l2-1",
        "b4-r4-l2-2",
        "b4-r4-l3-1",
        "b4-r4-l4-1",
        "b4-r4-l4-2",
        "b4-r4-l5-1",
        "b4-r4-l6-1",
        "b4-r4-l6-2",
        "b4-r4-l6-3",
        "b4-r4-l6-4",
        "b4-r4-m1-1",
        "b4-r4-m3-1",
        "b4-r4-m5-1",
        "b4-r4-m6-1",
        "b4-r4-m6-2",
        "b4-r4-m7-1",
        "b4-r4-m7-2",
        "b4-r4-m7-3",
        "b4-review-n4-1",
        "pr3499-d2-F2-1",
        "pr3510-d1-B-1",
        "pr3510-d1-B-2",
        "pr3510-d1-B-3",
        "pr3510-d1-B-4",
        "pr3510-d1-B-5",
        "pr3510-d1-B-6",
        "pr3510-d1-B-7",
        "pr3510-d1-B-8",
        "pr3510-d1-D-1",
        "pr3510-d1-F-3",
        "pr3510-d1-J-1",
        "pr3510-d1-J-2",
        "pr3510-d2-3-1",
        "pr3510-d2-3-2",
        "pr3510-d2-3-3",
        "pr3510-d2-4-1",
        "pr3510-d2-7-1",
        "pr3510-d2-9-1",
        "pr3510-d2-9-2",
        "pr3510-d2-9-3",
        "pr3510-r1-3-1",
        "pr3510-r1-3-2",
        "pr3510-r1-3-3",
        "pr3510-r1-3-4",
        "pr3510-r1-5-1",
        "pr3510-r1-5-2",
        "pr3510-r1-6-1",
        "pr3510-r1-6-2",
        "pr3510-r1-7-1",
        "pr3510-r1-7-2",
        "pr3510-r1-8-1",
        "pr3517-d2-2-1",
        "pr3518-d1-A-1",
        "pr3518-d1-A-2",
        "pr3518-d1-A-3",
        "pr3518-d1-A-5",
        "pr3518-d1-E-1",
        "pr3518-d1-E-2",
        "pr3518-d2-1-1",
        "pr3518-d2-2-1",
        "pr3518-d2-2-2",
        "pr3518-d2-2-3",
        "pr3518-d2-4-2",
        "pr3518-d2-4-4",
        "pr3518-r1-6-1",
        "rc1-01",
        "rc1-02",
        "rc1-03",
        "rc1-04",
        "rc1-05",
        "rc1-06",
        "rc1-07",
        "rc1-12",
    }
)
#: Rows that passed at B3 and are tagged now: the R13 named limits and
#: rc4-1, each tagged before B4.
TAGGED_SINCE_B3 = {"3260-13", "3260-14", "3260-16", "rc4-1"}
#: Rows that passed at B3 and fail now, by the stage that owns them: B4 does
#: not read a value as its first word when that word is a reference (Fable
#: round 2, B.4: the verdict would turn on the parse); B5's command clause
#: owns `export X=${X} in the entrypoint`.
OWNED_LATER = {"C-1980neg-121": "B5", "C-1980neg-92": "B5"}


@functools.cache
def _engine() -> Engine:
    return load("secrets")


@functools.cache
def _gate() -> tuple[rowset.Row, ...]:
    return tuple(
        r
        for r in rowset.load()
        if r.consumer == "grammar"
        and r.kind != "cost"
        and set(r.extra.get("part") or ()) & BUILT
        and set(r.extra["part"]) <= WITHIN
    )


def test_every_untagged_gate_row_passes():
    gate = [r for r in _gate() if not r.tag]
    assert {r.id for r in gate} == GATE
    scored = score.score(_engine(), gate)
    failed = [(x["id"], x["why"]) for x in scored if x["ok"] is not True]
    assert failed == []


def test_every_tagged_gate_row_names_its_limit():
    for r in _gate():
        if r.tag:
            assert r.tag.get("limit") or r.tag.get("ruling"), r.id
            assert r.tag.get("why"), r.id


def test_the_rows_tagged_since_b3_are_listed():
    passed = set(PASSED_B3.read_text().split())
    assert {r.id for r in rowset.load() if r.id in passed and r.tag} == TAGGED_SINCE_B3


def test_no_row_that_passed_at_b3_fails():
    passed = set(PASSED_B3.read_text().split())
    rows = [r for r in rowset.load() if r.id in passed and not r.tag]
    assert passed <= {r.id for r in rowset.load()}
    failed = {x["id"] for x in score.score(_engine(), rows) if x["ok"] is not True}
    assert failed == set(OWNED_LATER)


@pytest.mark.parametrize(
    "prop",
    [
        "atom_never_key",
        "atoms_in_readers",
        "shape_spans",
        "glued_neighbours",
        "mark_like_whole_only",
        "comment_in_parsed_block",
    ],
)
def test_the_engine_properties_hold(prop):
    assert properties.run(_engine(), [], {prop}) == []
