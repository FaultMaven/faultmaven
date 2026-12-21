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


#: The untagged gate rows, by id: the gate is pinned, so a row re-parted or
#: tagged out of it shows here.
GATE = frozenset(
    {
        "3174-12",
        "3174-13",
        "3174-14",
        "3174-15",
        "3174-4",
        "3174-5",
        "3174-7",
        "3174-8",
        "3178-discord-0",
        "3178-discord-1",
        "3178-discord-2",
        "3178-mailchimp-0",
        "3178-mailchimp-1",
        "3178-mailchimp-2",
        "3178-sendgrid-0",
        "3178-sendgrid-1",
        "3178-sendgrid-2",
        "3178-square-0",
        "3178-square-1",
        "3178-square-2",
        "3178-stripe-0",
        "3178-stripe-1",
        "3178-stripe-2",
        "3178-telegram-0",
        "3178-telegram-1",
        "3178-telegram-2",
        "3297-1",
        "3297-2",
        "3297-3",
        "3297-4",
        "3301-1",
        "3301-2",
        "3301-3",
        "3301-4",
        "3301-5",
        "3303-1",
        "3303-10",
        "3303-11",
        "3303-12",
        "3303-13",
        "3303-14",
        "3303-15",
        "3303-16",
        "3303-17",
        "3303-2",
        "3303-21",
        "3303-22",
        "3303-23",
        "3303-24",
        "3303-25",
        "3303-26",
        "3303-28",
        "3303-29",
        "3303-3",
        "3303-30",
        "3303-31",
        "3303-38",
        "3303-4",
        "3303-43",
        "3303-44",
        "3303-5",
        "3303-6",
        "3303-7",
        "3303-8",
        "3303-9",
        "I-idem-3270-14",
        "I-idem-3473-2",
        "I-idem-3473-3",
        "I-idem-3473-ctl-4",
        "I-idem-3487-10",
        "I-idem-3487-11",
        "I-idem-3487-12",
        "I-idem-3487-ctl-13",
        "pr3520-F1-1",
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
    # ownership_breaking_neighbour (about 150 s) runs in the stage's local
    # gate command: python -m tests.eval.redaction_acceptance.properties
    # --engine secrets --only <the eight gated properties>
    # Rows tagged for rule 3a are not idempotent until B4 builds it; stage
    # B3's gate pins them as the only such rows.
    cases = [c for c in _cases() if c[0] not in _rule_3a()]
    assert properties.run(_engine(), cases, {prop}) == []


def _rule_3a() -> set[str]:
    return {
        r.id
        for r in rowset.load()
        if r.tag and str(r.tag.get("limit", "")).startswith("B4: rule 3a")
    }
