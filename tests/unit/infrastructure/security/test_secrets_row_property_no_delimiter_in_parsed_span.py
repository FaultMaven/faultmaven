"""The single-pass engine's `no_delimiter_in_parsed_span` over every committed row (plan 7 §5;
gated since stage B1). One file a property: CI schedules whole files."""

import pytest

from tests.eval.redaction_acceptance import properties
from tests.eval.redaction_acceptance.engines import load

pytestmark = pytest.mark.unit


def test_no_delimiter_in_parsed_span_holds_on_every_committed_row():
    assert (
        properties.committed_row_failures(
            load("secrets"), "no_delimiter_in_parsed_span"
        )
        == []
    )
