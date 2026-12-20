"""Stage B1's acceptance gate (plan 7 §7): the single-pass finder on the
rows of its parts, and the properties it must hold at zero failures.

The gate rows are the grammar rows whose parts touch MK, SH or NW and lie
within what B1 builds (MK, SH, NW, BD and the single pass S). Every untagged
one must pass; a tagged one (a named limit) is scored and listed, never
counted as passed. A pass here discharges no row: B5 re-runs every row on
the whole engine.
"""

from __future__ import annotations

import functools

import pytest

from tests.eval.redaction_acceptance import properties, rowset, score
from tests.eval.redaction_acceptance.engines import Engine, load

pytestmark = pytest.mark.unit

BUILT = {"MK", "SH", "NW"}
WITHIN = BUILT | {"BD", "S"}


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
    assert len(gate) >= 50  # 73 with the rows held local (#3519) restored
    failed = [x["id"] for x in score.score(_engine(), gate) if x["ok"] is not True]
    assert failed == []


def test_every_tagged_gate_row_names_its_limit():
    for r in _gate():
        if r.tag:
            assert r.tag.get("limit") or r.tag.get("ruling"), r.id
            assert r.tag.get("why"), r.id


@pytest.mark.parametrize("prop", ["atom_never_key", "atoms_in_readers", "shape_spans"])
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
    # ownership_breaking_neighbour (about 150 s) runs in the stage's local
    # gate command: python -m tests.eval.redaction_acceptance.properties
    # --engine secrets --only <the eight gated properties>
    assert properties.run(_engine(), list(_cases()), {prop}) == []
