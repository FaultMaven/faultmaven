"""The text of a cause re-check's status (#2811): why a cause-bound
causal_absence row does not count toward the cause leg yet, rendered from its
code and typed parameters, the ones the record holds (``RecheckWhy``,
``CauseOutcome``). The ``<fix_verification>`` block states it beside the row."""

from typing import Optional

from faultmaven.modules.case.contracts import (
    CauseOutcome,
    NoConfirmingWindow,
    NoWindowKind,
    RecheckReason,
    RecheckWhy,
    UncitedKind,
    UncitedRecheck,
)

_TEXTS = {
    RecheckReason.HELD_OPEN: "the cause's identification is held open",
    RecheckReason.DISCONFIRMATION: "it is a failed fix's disconfirmation",
    RecheckReason.PREDATES_POSITING: (
        "its data predates the cause's positing (turn {turn})"
    ),
    RecheckReason.PREDATES_FAILED_FIX: (
        "its data predates the failed fix seen at turn {turn}"
    ),
    RecheckReason.OUTSIDE_WINDOW: "it is outside the latest observed fix's window",
    RecheckReason.OTHER_CAUSE: (
        "it re-checks a cause the fix executed at turn {turn} was not run against"
    ),
}


def recheck_text(why: Optional[RecheckWhy]) -> Optional[str]:
    """The clause for ``why``, or None for a row that counts."""
    if why is None or why.reason == RecheckReason.COUNTS:
        return None
    if why.reason == RecheckReason.NO_CONFIRMING_WINDOW:
        return no_window_text(why.window)
    if why.reason == RecheckReason.UNCITED:
        return uncited_text(why.uncited)
    return _TEXTS[why.reason].format(turn=why.turn)


def recorded_why(cause: CauseOutcome, code: RecheckReason) -> Optional[RecheckWhy]:
    """A row's ``RecheckWhy`` as the record holds it: its code, with the
    parameters ``CauseOutcome`` holds once for every row of that code."""
    if code == RecheckReason.COUNTS:
        return None
    if code == RecheckReason.NO_CONFIRMING_WINDOW:
        return RecheckWhy(code, window=cause.no_confirming_window)
    if code == RecheckReason.UNCITED:
        return RecheckWhy(code, uncited=cause.uncited)
    turn = {
        RecheckReason.PREDATES_POSITING: cause.posited_turn,
        RecheckReason.PREDATES_FAILED_FIX: cause.latest_disconfirmation_turn,
        RecheckReason.OTHER_CAUSE: cause.other_cause_fix_turn,
    }.get(code)
    return RecheckWhy(code, turn=turn)


def no_window_text(window: NoConfirmingWindow) -> str:
    """Why no fix window confirms."""
    if window.kind == NoWindowKind.OFF_CAUSE_ATTEMPT:
        return (
            f"the fix executed at turn {window.fix_turn} did not act on the cause "
            "now identified; only a fix of that cause can confirm it"
        )
    pending = (
        f"; the newer fix (executed turn {window.newer_fix_turn}) is not "
        "re-checked yet"
        if window.newer_fix_turn is not None
        else None
    )
    if window.kind == NoWindowKind.NO_LONGER_IDENTIFIED:
        return (
            f"the fix executed at turn {window.fix_turn} acted on a cause no "
            "longer identified"
        ) + (pending or "; only a fix of the cause now identified can confirm it")
    if window.kind == NoWindowKind.FAILED:
        which = (
            "the fix done outside the case"
            if window.fix_turn is None
            else f"the fix executed at turn {window.fix_turn}"
        )
        # The turns the record holds, the failure's only when it is held.
        failed_at = (
            f" at turn {window.failure_turn}" if window.failure_turn is not None else ""
        )
        seen = f"{which} was seen failing{failed_at}"
        return seen + (pending or "; only a new fix can confirm")
    # LATEST_FAILED: no fix window was observed (#2583).
    return "no re-check after the latest fix is on record; re-check the cause after it"


def uncited_text(uncited: UncitedRecheck) -> str:
    """Why a window-bound cause re-check confirms nothing, naming the rows to
    re-check: the root's own state rows first (#3382), then the cited basis
    (#2557)."""
    if uncited.kind == UncitedKind.NO_ROOT:
        return "no root cause is identified to confirm"
    if uncited.kind == UncitedKind.CITED and uncited.state_row_ids:
        basis = (
            f" or {', '.join(uncited.cited_row_ids)} (the cited basis)"
            if uncited.cited_row_ids
            else ""
        )
        return (
            "it re-checks a row that does not bind to the root cause; name one of "
            f"{', '.join(uncited.state_row_ids)} (the root's state){basis}"
        )
    if uncited.kind == UncitedKind.CITED:
        return (
            "it re-checks a row that does not bind to the root cause; name one of "
            f"{', '.join(uncited.cited_row_ids)} (the cited basis)"
        )
    # #3382: a root is identified without a cited row, so what it lacks is
    # a row a re-check binds to, not a verdict.
    return (
        "the root cause has no row a re-check binds to yet: one its "
        "terminal verdict cites, or one showing its state once a fix of it "
        "is registered"
    )
