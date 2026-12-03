"""Shared recovery for responses the provider cut at the output cap.

``LLMResponse.stop_reason`` makes truncation *visible*; this module is what
most callers should *do* about it. The pattern is always the same — call, and
if the provider says it ran out of room, give it more room once and call again
— and writing it inline at every consumer is how it ends up written at none of
them.

Why this is not just reused from the engine
-------------------------------------------
``milestone_engine`` already has a truncation ladder (#513), and it is good,
but it is not extractable as-is: its ``_on_truncation`` is a closure over the
structured-output constants, a ``bypass_cache`` flag, and a ``with_retry``
loop whose ``OutputTruncationError(cap_reached=True)`` hands off to a
case-scoped minimal-prompt degrade needing a ``case`` and a ``user_message``.
None of that means anything to a KB synthesis call or a runbook conversion.

What generalises is only the first rung: raise the cap, try once more, and
tell the caller what state it ended in. The escalate-to-degrade tail stays
engine-only, where the case context that drives it lives.

Deciding what to do when the retry is ALSO cut is the caller's job, and the
answer differs per consumer — a read path returns the partial with a notice
attached, a write path refuses to persist at all. This helper therefore never
raises on ordinary truncation; it returns the response and lets the caller
read ``is_truncated``.

The one exception is a caller-declared output floor (#1117). A call carrying
``min_output_tokens`` makes the router RAISE ``LLMOutputFloorError`` on a
starved MAX_TOKENS stop instead of returning it — the same failure this
helper's retry rung exists to recover, just surfaced as an exception because
the caller pre-declared the body unusable. So the first attempt's floor
violation is treated exactly like a first truncation: retry once at the
bigger cap. Only when the RETRY also starves (or there is no headroom left to
retry into) does the error propagate — at that point "fail loudly" is the
floor's whole contract, and returning a partial would hand the caller the
body it said it cannot use.

Inside a turn the retry is also judged against the turn budget (#3238): it
asks for a bigger completion than the attempt that was just cut, so that
attempt's duration estimates the least it costs (see the comment at the check
for where the estimate runs high). When what is left of the turn is less, the
retry is not sent. The call ends as it would with no headroom, or, for a
caller that cannot use a partial (``raise_if_unaffordable``), raises
``TruncationRetryUnaffordable`` carrying the measured duration. Outside a turn the
budget reads ``None`` and the check is inert.
"""

import logging
import time
from typing import Awaitable, Callable, Optional

from faultmaven.core.investigation.turn_budget import (
    can_afford_next_attempt,
    spendable_turn_budget,
)
from faultmaven.exceptions import LLMOutputFloorError, TruncationRetryUnaffordable

from .providers import LLMResponse

logger = logging.getLogger(__name__)

# Prefixed to prose handed onward after a cut we could not recover from.
#
# This is a NOTICE bolted onto real content, not a placeholder that REPLACES
# it — the substitute-a-sentinel-string channel is the anti-pattern #1094
# retired, and reintroducing it here would undo that. The wording is aimed at
# an LLM reader as much as a human one: several consumers feed this text
# straight back into a model that must not treat it as a complete answer.
#
# It goes at the HEAD, and that is load-bearing rather than stylistic. Every
# consumer that annotates feeds a relay which trims to a character cap by
# KEEPING THE HEAD — ``MilestoneEngine._format_tool_result`` gives a kb_qa
# answer 7410 characters and cuts the rest, and ``_truncate_tool_result`` does
# the same for tier-2. A response that filled a 2000-token cap is roughly
# 7800-8200 characters, so a notice appended at the tail lands squarely in the
# dropped region — dropped, that is, in exactly the case where the answer is
# longest and its incompleteness matters most. At the head it always survives.
#
# This is the same conclusion the engine reached for system feedback, which is
# prepended for exactly this reason ("the turn record truncates feedback
# head-first" — see ``_withdraw_stale_solution_proposals``). Any notice that
# must outlive a head-keeping trim belongs at the front.
TRUNCATION_NOTICE = (
    "[TRUNCATED: the answer below hit the model's output limit and stops "
    "mid-answer. Treat it as incomplete — do not read the absence of further "
    "content as an absence of further information.]"
)


def annotate_if_truncated(text: str, response: LLMResponse) -> str:
    """Prefix :data:`TRUNCATION_NOTICE` to *text* when *response* was cut.

    Head-first, so the notice survives the head-keeping character caps every
    consumer of this text sits behind. See the constant for the arithmetic.
    """
    if not response.is_truncated:
        return text
    return f"{TRUNCATION_NOTICE}\n\n{text.lstrip()}"


async def generate_with_truncation_retry(
    call: Callable[[int], Awaitable[LLMResponse]],
    *,
    max_tokens: int,
    ceiling: Optional[int] = None,
    label: str = "llm call",
    min_output_tokens: Optional[int] = None,
    raise_if_unaffordable: bool = False,
) -> LLMResponse:
    """Run *call*, and retry once with a bigger cap if the body was cut.

    The retry differs from the first attempt only in the cap, and the router's
    response cache does not key on the cap — so a cached first attempt would be
    handed straight back and no retry would actually happen, silently, reading
    exactly like a genuine second truncation. That is closed at the router
    rather than here: a response the provider reported as cut is never stored,
    so there is nothing under the key for the retry to be answered from, and no
    caller has to remember to pass a bypass flag (#1094).

    Args:
        call: Coroutine function taking the generation cap to use and returning
            the response. Callers close over everything else (prompt, model,
            temperature) so this helper stays agnostic to how the call is made
            — router ``route``, ``dispatch.send_to_model``, both work.
        max_tokens: The cap for the first attempt.
        ceiling: Highest cap the retry may use. Defaults to ``2 *`` the
            EFFECTIVE first cap (see ``min_output_tokens``), i.e. exactly one
            doubling. Bounds what a single logical call may spend chasing an
            answer that keeps overrunning.
        label: Short description used in the log lines.
        min_output_tokens: The floor the wrapped call declares, when it
            declares one. Required for the retry to be a real retry:
            ``route()`` raises any cap below the floor UP to the floor, so a
            helper reasoning from the nominal ``max_tokens`` computes a retry
            cap the router then bumps back to the same effective value —
            whenever ``floor >= 2 * max_tokens`` both attempts run at an
            identical effective cap, byte-identical requests billed twice for
            a guaranteed second failure. Passing the floor here makes the
            helper's arithmetic match the router's: the doubling is applied to
            what the first attempt ACTUALLY ran at.
        raise_if_unaffordable: What a retry the turn cannot afford ends in.
            False: what no headroom ends in, the partial response returned
            or the floor error re-raised. True: ``TruncationRetryUnaffordable``,
            for a caller with a better next step than a partial.

    Returns:
        The response from the last attempt — which MAY still be truncated. Read
        ``is_truncated`` on it; do not assume success.

    ``UNKNOWN`` never triggers a retry. A provider that reports no stop reason
    is not evidence of a cut, and retrying every such call at double the cap
    would double the bill for the majority of traffic on providers that simply
    do not tell us.

    Raises:
        LLMOutputFloorError: only for a floor-carrying call whose RETRY was
            also starved below the floor, or that had no cap headroom (or, by
            default, no turn budget) left to retry into. A floor violation on
            the first attempt is recovered here like any other truncation —
            one retry at the bigger cap.
        TruncationRetryUnaffordable: with ``raise_if_unaffordable``, when the
            turn cannot afford the retry.
    """
    # The cap the first attempt ACTUALLY runs at — the router raises anything
    # below the declared floor up to it, so this is what the doubling must be
    # measured from (see ``min_output_tokens``).
    effective_max = max(max_tokens, min_output_tokens or 0)
    limit = ceiling if ceiling is not None else effective_max * 2
    retry_cap = min(effective_max * 2, limit)
    has_headroom = retry_cap > effective_max

    # One rung, two ways in: a response the provider marked cut, or the floor
    # error the router raises for a starved floored call. They are the same
    # failure — the answer did not fit — so they share one retry decision
    # rather than two near-identical blocks that can drift apart.
    first_error: Optional[LLMOutputFloorError] = None
    started = time.monotonic()
    try:
        response = await call(effective_max)
        if not response.is_truncated:
            return response
        reason = "truncated"
    except LLMOutputFloorError as exc:
        first_error = exc
        response = None
        reason = "starved below its output floor"
    attempt_seconds = time.monotonic() - started

    # The retry asks for more output than the attempt just cut, so that
    # attempt's duration estimates the least it can cost. An estimate, not a
    # bound: it also holds any 429 wait inside the send, a router failover
    # before the provider that answered, and a prefill the retry may read from
    # the prompt cache, so such a first attempt can refuse a retry that would
    # have fit. No fraction of it is taken: at #3238's 60 s cut and 55 s left,
    # 0.6 of it would send the retry that could not finish.
    spendable = spendable_turn_budget()
    affordable = can_afford_next_attempt(spendable, 0.0, attempt_seconds)
    if has_headroom and not affordable and raise_if_unaffordable:
        logger.warning(
            "%s %s at max_tokens=%s after %.1fs; %.1fs of the turn left, "
            "not retrying at %s",
            label,
            reason,
            effective_max,
            attempt_seconds,
            spendable,
            retry_cap,
        )
        raise TruncationRetryUnaffordable(
            f"{label} {reason} at max_tokens={effective_max} after "
            f"{attempt_seconds:.1f}s; the turn has {spendable:.1f}s left for "
            f"a retry at {retry_cap}",
            attempt_seconds=attempt_seconds,
        ) from first_error

    if not has_headroom or not affordable:
        logger.warning(
            "%s %s at max_tokens=%s, %s — %s",
            label,
            reason,
            effective_max,
            (
                f"already at the ceiling ({limit})"
                if not has_headroom
                else f"after {attempt_seconds:.1f}s with {spendable:.1f}s of "
                f"the turn left"
            ),
            (
                "no room to retry into, re-raising"
                if first_error is not None
                else "returning the partial response"
            ),
        )
        if first_error is not None:
            raise first_error
        return response

    logger.warning(
        "%s %s at max_tokens=%s; retrying once at %s",
        label,
        reason,
        effective_max,
        retry_cap,
    )
    retried = await call(retry_cap)
    # The retry can end either way regardless of how the first attempt failed:
    # a floored call whose retry merely truncates (floor met) returns the
    # partial like any other, and the labelled retry-also-failed signal is
    # emitted for both — it was previously lost on exactly the calls that
    # opted into stricter guarantees.
    if retried.is_truncated:
        logger.warning(
            "%s truncated again at max_tokens=%s — returning the partial "
            "response for the caller to handle",
            label,
            retry_cap,
        )
    return retried
