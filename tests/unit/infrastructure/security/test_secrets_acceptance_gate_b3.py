"""Stage B3's acceptance gate (plan 7 §7): the structure readers (ST: JSON,
YAML, the tree walker, string descent) on the rows of their part, and every
property on the engine as built.

The gate rows are the grammar rows whose parts include ST and lie within
what B1-B3 build. Every untagged one must pass; a tagged one (a named limit)
is scored and listed, never counted as passed. No row that passed at B2
(``rows/passed_b2.txt``) fails, unless it is tagged, or listed with the stage
that owns it (``OWNED_LATER``). A pass here discharges no row: B5 re-runs
every row on the whole engine.
"""

from __future__ import annotations

import functools

import pytest

from tests.eval.redaction_acceptance import properties, rowset, score
from tests.eval.redaction_acceptance.engines import Engine, load

pytestmark = pytest.mark.unit

BUILT = {"ST"}
WITHIN = BUILT | {"MK", "SH", "NW", "BD", "S", "KY", "VL"}
PASSED_B2 = rowset.ROWS_DIR / "passed_b2.txt"
#: Rows that passed at B2 and fail at B3, by the stage that owns them: the
#: structure reader now gives the keyed span, and the shape-split rule
#: inside it is CR's (B5).
OWNED_LATER = {
    "pr3518-d2-3-1": "B5",
    "pr3518-d2-3-2": "B5",
    "pr3518-d2-3-3": "B5",
    "pr3518-d2-3-4": "B5",
}

#: The untagged gate rows, by id: the gate is pinned, so a row re-parted or
#: tagged out of it shows here.
GATE = frozenset(
    {
        "2025-1",
        "2025-2",
        "2025-3",
        "3260-1",
        "3260-10",
        "3260-11",
        "3260-12",
        "3260-15",
        "3260-17",
        "3260-18",
        "3260-19",
        "3260-2",
        "3260-20",
        "3260-21",
        "3260-22",
        "3260-23",
        "3260-24",
        "3260-27",
        "3260-28",
        "3260-29",
        "3260-3",
        "3260-30",
        "3260-4",
        "3260-7",
        "3260-8",
        "3291-1",
        "3291-10",
        "3291-2",
        "3291-3",
        "3291-4",
        "3291-5",
        "3291-7",
        "3291-9",
        "3303-42",
        "3516-1",
        "I-3274-77",
        "I-3274-78",
        "I-3471-0",
        "I-3471-3",
        "I-3471-ctl-1",
        "I-3504-32",
        "I-3505-34",
        "I-3505-ctl-35",
        "I-3508-42",
        "I-3508-43",
        "I-3508-44",
        "I-3512-47",
        "I-3512-48",
        "I-3513-49",
        "I-3513-ctl-50",
        "I-3516-0",
        "I-3516-1",
        "b3-ruling-k8s-1",
        "b3-ruling-k8s-2",
        "b3-ruling-k8s-3",
        "b3-ruling-k8s-4",
        "b3-ruling-ssm-1",
        "b3-ruling-ssm-2",
        "pr3499-d2-F1-3",
        "pr3499-d2-F1-4",
        "pr3499-d2-F4-1",
        "pr3499-ruling-d2-1",
        "pr3499-ruling-d2-2",
        "pr3517-d1-C-1",
        "pr3517-r1-1-1",
        "pr3517-r1-1-3",
        "pr3517-r1-1-4",
        "pr3517-r1-1-5",
        "pr3517-r1-1-6",
        "pr3518-d1-A-4",
        "pr3518-d1-F-1",
        "pr3518-d1-F-2",
        "pr3518-d1-G-1",
        "pr3518-d2-4-1",
        "pr3518-d2-4-3",
        "pr3518-d2-5-1",
        "pr3518-d2-6-1",
        "pr3518-d2-6-2",
        "pr3518-r1-10-1",
        "pr3518-r1-10-2",
        "pr3518-r1-3-1",
        "pr3518-r1-3-2",
        "pr3518-r1-4-1",
        "pr3518-r1-4-2",
        "pr3518-r1-5-1",
        "pr3518-r1-8-1",
        "pr3518-r1-9-1",
        "rc1-08",
        "rc1-09",
        "rc1-13",
    }
)


@functools.cache
def _engine() -> Engine:
    return load("secrets")


@functools.cache
def _gate() -> tuple[rowset.Row, ...]:
    return tuple(
        r
        for r in rowset.load()
        if r.consumer == "grammar"
        and set(r.extra.get("part") or ()) & BUILT
        and set(r.extra["part"]) <= WITHIN
    )


@functools.cache
def _cases() -> tuple[tuple[str, str], ...]:
    return tuple((r.id, r.text) for r in rowset.load() if r.text)


def test_every_untagged_gate_row_passes():
    gate = [r for r in _gate() if not r.tag]
    assert {r.id for r in gate} == GATE
    failed = [x["id"] for x in score.score(_engine(), gate) if x["ok"] is not True]
    assert failed == []


def test_every_tagged_gate_row_names_its_limit():
    for r in _gate():
        if r.tag:
            assert r.tag.get("limit") or r.tag.get("ruling"), r.id
            assert r.tag.get("why"), r.id


def test_no_row_that_passed_at_b2_fails():
    passed = set(PASSED_B2.read_text().split())
    rows = [r for r in rowset.load() if r.id in passed and not r.tag]
    assert passed <= {r.id for r in rowset.load()}
    failed = {x["id"] for x in score.score(_engine(), rows) if x["ok"] is not True}
    assert failed == set(OWNED_LATER)


@pytest.mark.parametrize(
    "prop", ["atom_never_key", "atoms_in_readers", "shape_spans", "glued_neighbours"]
)
def test_the_engine_properties_hold(prop):
    assert properties.run(_engine(), [], {prop}) == []


@pytest.mark.parametrize(
    "prop",
    [
        "idempotent",
        "ownership_redacted_neighbour",
        "no_delimiter_in_parsed_span",
        "cap_stable",
    ],
)
def test_the_row_properties_hold_on_every_committed_row(prop):
    # Excused until B4, as at B1: the text-after half of mark_like_whole_only
    # and comment_in_parsed_block; and ownership_breaking_neighbour (below).
    assert properties.run(_engine(), list(_cases()), {prop}) == []


#: Rows whose breaking neighbour changes what is owned. A parse error leaves
#: the rest of its run to the line reader, so the raw and the redacted
#: neighbour split the run differently: D17's class, which B4's bounded
#: second parse closes, and B4's gate runs this property at zero. Pinned so
#: the count cannot grow unseen.
BREAKING_NEIGHBOUR_ROWS = 195


def test_the_breaking_neighbour_failures_are_pinned_until_b4():
    failures = properties.run(
        _engine(), list(_cases()), {"ownership_breaking_neighbour"}
    )
    assert len({f[1] for f in failures}) == BREAKING_NEIGHBOUR_ROWS
