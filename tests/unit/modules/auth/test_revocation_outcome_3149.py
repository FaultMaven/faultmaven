"""``revocation_outcome``: what a failed account-wide revocation left in force.

The one clause every caller that reports the failure uses (#3149), #3146's
ruled wording, read off the exception: the watermark when one is exactly a
``datetime`` on a ``TokenRevocationIncomplete``, else the caller's own
"still valid" sentence. Named by ``exception_log_name``, never the text.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from faultmaven.modules.auth.exceptions import (
    TokenRevocationIncomplete,
    revocation_outcome,
)

pytestmark = pytest.mark.unit

WATERMARK = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)
STILL_VALID = "Their outstanding tokens are STILL VALID."


@pytest.mark.parametrize(
    ("code", "is_stamp", "since"),
    [
        ("REVOCATION_STAMP_LATE", True, ""),
        ("REVOCATION_STAMP_FAILED", True, ""),
        # Ruling A: the first write's bare now() covers no clock allowance.
        ("REVOCATION_STAMP_FAILED", False, "shortly before or "),
    ],
)
def test_a_landed_watermark_is_stated_as_in_force(code, is_stamp, since):
    error = TokenRevocationIncomplete(
        "secret-detail",
        error_code=code,
        watermark_before=WATERMARK,
        watermark_is_stamp=is_stamp,
    )

    assert revocation_outcome(error, STILL_VALID) == (
        f"a revocation watermark at or after {WATERMARK.isoformat()} IS in "
        "force, so tokens issued up to it are refused, but no final stamp was "
        "confirmed within the clock allowance "
        f"(TokenRevocationIncomplete[{code}]): a token minted {since}while this "
        "call ran, on any replica, may survive."
    )


def test_no_watermark_carries_the_callers_still_valid_sentence():
    error = TokenRevocationIncomplete(
        "secret-detail", error_code="REVOCATION_WRITE_FAILED"
    )

    assert revocation_outcome(error, STILL_VALID) == (
        "their token revocation watermark could not be written: "
        "TokenRevocationIncomplete[REVOCATION_WRITE_FAILED]. "
        "Their outstanding tokens are STILL VALID."
    )


def test_another_exception_reports_no_watermark():
    error = RuntimeError("redis://user:secret-detail@host")
    error.watermark_before = WATERMARK

    assert revocation_outcome(error, STILL_VALID) == (
        "their token revocation watermark could not be written: RuntimeError. "
        "Their outstanding tokens are STILL VALID."
    )


@pytest.mark.parametrize("watermark", [WATERMARK.isoformat(), 1764581400.0])
def test_a_watermark_that_is_not_a_datetime_is_none(watermark):
    error = TokenRevocationIncomplete(
        "secret-detail",
        error_code="REVOCATION_STAMP_LATE",
        watermark_before=watermark,
    )

    outcome = revocation_outcome(error, STILL_VALID)

    assert outcome.startswith("their token revocation watermark could not be written")
    assert "IS in force" not in outcome


@pytest.mark.parametrize("watermark", [WATERMARK, None])
def test_the_clause_never_holds_the_exceptions_text(watermark):
    error = TokenRevocationIncomplete(
        "secret-detail",
        error_code="REVOCATION_STAMP_FAILED",
        watermark_before=watermark,
    )

    outcome = revocation_outcome(error, STILL_VALID)

    assert "secret-detail" not in outcome
    assert "Token revocation failed" not in outcome
