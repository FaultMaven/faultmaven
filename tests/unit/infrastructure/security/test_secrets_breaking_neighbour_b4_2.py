"""Stage B4's ownership_breaking_neighbour gate, shards 4 and 5 of
``structure_gate.SHARDS`` (one file a pair: CI schedules whole files):
every breaker but the named limits' rows at zero (rule 3a)."""

import pytest

from tests.eval.redaction_acceptance import structure_gate
from tests.eval.redaction_acceptance.engines import load

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("shard", [4, 5])
def test_only_the_named_limits_rows_fail_a_breaking_neighbour(shard):
    for limit, (failing, pinned) in structure_gate.breaking_neighbour_shard(
        load("secrets"), shard
    ).items():
        assert failing == pinned, limit
