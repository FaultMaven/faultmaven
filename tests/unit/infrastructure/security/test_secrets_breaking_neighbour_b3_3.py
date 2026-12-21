"""Stage B3's ownership_breaking_neighbour pin, shards 6 and 7 of
``structure_gate.SHARDS`` (one file a pair: CI schedules whole files)."""

import pytest

from tests.eval.redaction_acceptance import structure_gate
from tests.eval.redaction_acceptance.engines import load

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("shard", [6, 7])
def test_the_breaking_neighbour_failures_are_pinned_until_b4(shard):
    failing, pinned = structure_gate.breaking_neighbour_shard(load("secrets"), shard)
    assert failing == pinned
