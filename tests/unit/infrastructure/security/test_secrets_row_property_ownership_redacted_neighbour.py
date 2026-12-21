"""The single-pass engine's `ownership_redacted_neighbour` over every committed row (plan 7 §5;
gated since stage B1). One file a property: CI schedules whole files."""

import pytest

from tests.eval.redaction_acceptance import properties
from tests.eval.redaction_acceptance.engines import load

pytestmark = pytest.mark.unit


def test_ownership_redacted_neighbour_holds_on_every_committed_row():
    assert (
        properties.committed_row_failures(
            load("secrets"), "ownership_redacted_neighbour"
        )
        == []
    )
