"""The turn-wide deadline, and the budget the LLM retry ladder spends against it.

A turn is a BOUNDED operation: ``submit_turn`` runs the turn's PREPARATION
(``InvestigationService.prepare_turn``: everything up to, and not including, the
commit) under an ``asyncio.wait_for`` whose ceiling is ``AGENT_REQUEST_TIMEOUT``
(resolved per-provider), then commits it (``commit_turn``) outside that bound,
because a cancellation that lands inside a commit leaves its outcome unknown
(#1882). The commit is paid for out of the same ceiling: ``commit_turn`` refuses
to start one with less than ``TURN_COMMIT_RESERVE_SECONDS`` left, and every LLM
step leaves that reserve unspent. Inside the bound the engine runs an LLM retry
ladder whose own
worst-case cost is a function of a DIFFERENT setting in a DIFFERENT settings
class — ``LLM_REQUEST_TIMEOUT`` / ``LLMSettings.provider_timeout_overrides``.
Nothing related the two, so the ladder could begin an attempt it had no room to
finish, and the turn-wide ``wait_for`` cancelled it part-way through
(#1278, #1292).

Being cancelled mid-ladder costs twice:

* The retry classification never runs, so the caller gets an opaque
  ``504 REQUEST_TIMEOUT`` instead of the honest ``503 LLM_PROVIDER_UNAVAILABLE``
  + ``Retry-After`` that the LLM error path already produces.
* The cancellation also stops the router's circuit breaker from accumulating
  failures at its normal rate, so the same full-budget failure repeats instead
  of fast-failing.

The invariant this module exists to hold is: **a bounded operation must not
begin a step it cannot finish inside its own bound.**

Two pieces, deliberately separate:

``bind_turn_deadline`` / ``remaining_turn_budget`` / ``spendable_turn_budget``
    The RUNTIME budget. The API layer binds the deadline where it applies the
    ``wait_for`` (the only place that knows both the ceiling and the instant it
    started); the retry ladder reads what is left. Carried in a
    :class:`~contextvars.ContextVar` for the same reason
    ``infrastructure.llm.metering.active_token_tracker`` is — every LLM call
    made while handling one turn is many frames below the binding site, and
    threading a deadline through each of them would be a signature change on
    every layer in between.

    **Unbound means unbounded.** ``remaining_turn_budget()`` returns ``None``
    outside a bound turn (direct-call tests, background jobs, the CLI), and
    every consumer treats ``None`` as "no ceiling", which is exactly the
    behaviour those paths had before. That is also why a guard here is only as
    good as its binding site, and why the binding is pinned by its own test.

``worst_case_ladder_plan``
    The static ARITHMETIC, for reporting a configuration rather than for
    running one. Answers "given these two independently-configured timeouts,
    can the ladder complete inside the turn, and how many provider attempts
    does the turn budget actually buy?" — the cross-check #1292 asked for. Pure
    and side-effect free so the answer can be pinned at real configured values
    rather than at scaled-down test ones.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Dict, Iterator, List, Optional, Sequence

# The monotonic instant by which the current turn must be finished, or None when
# no turn-wide ceiling is in force. Monotonic (not wall clock) because the value
# is only ever used as a duration difference and must not move under an NTP step.
_turn_deadline: ContextVar[Optional[float]] = ContextVar("turn_deadline", default=None)
# Whether the deadline above is moved earlier by ``hold_back_turn_budget``.
_turn_held_back: ContextVar[bool] = ContextVar("turn_held_back", default=False)

# The failures of the judged model call in progress, by send key, or None
# outside one (#2319). One dict per binding: a routed attempt's send runs under
# its ``asyncio.timeout`` in the caller's task (#2983), and a send in a
# ``wait_for`` child task (the ladder's backstop) on a copy of this context;
# both append to the same dict.
_model_failures: ContextVar[Optional[Dict[str, List[BaseException]]]] = ContextVar(
    "model_failures", default=None
)


@contextmanager
def collect_model_failures(into: Dict[str, List[BaseException]]) -> Iterator[None]:
    """Collect into ``into`` every model send that fails in the enclosed block.

    Bound around a judged model call only — the tool loop's send and each
    ``with_retry`` attempt — never turn-wide: a send outside every binding (the
    triage, intent resolution, a tool's answerer) is recorded nowhere.
    """
    token = _model_failures.set(into)
    try:
        yield
    finally:
        _model_failures.reset(token)


def record_model_failure(key: str, exc: BaseException) -> None:
    """Record that the provider configuration ``key`` failed one send with ``exc``.

    Called by the model dispatch only; inert outside a binding.
    """
    failures = _model_failures.get()
    if failures is not None:
        failures.setdefault(key, []).append(exc)


# Headroom deliberately left unspent at the end of the turn budget.
#
# The point of stopping early is to return a CLASSIFIED error, and building and
# returning it is not free: the ladder's ErrorResult becomes a
# MilestoneEngineError, unwinds through the engine and the turn service, and is
# mapped at the API boundary. Spending the budget down to the last millisecond
# would hand that work to the very ``wait_for`` we are trying to beat, and the
# caller would get the opaque 504 anyway.
#
# One second, not more: the reserve is pure loss on the healthy path, where it
# is the window in which a response that WOULD have arrived is cut short
# instead. That window is nearly worthless in practice — a turn whose LLM call
# only returns with under a second of budget left has no room for the
# post-processing that follows it and was going to be cancelled regardless — but
# it is not zero, so the constant is kept small and named rather than inlined.
TURN_BUDGET_RESERVE_SECONDS = 1.0


# The time a turn keeps back, at the end of its budget, for its ONE commit
# (#1882). The route's ``wait_for`` bounds only the preparation, and
# ``commit_turn`` checks what is left before it starts: with less than this,
# the turn answers the same 504 ``REQUEST_TIMEOUT`` a timeout does, with nothing
# committed. Started, the commit runs to completion whatever the clock says.
# After it the response still awaits the route's auto-title (bounded by
# ``AUTO_TITLE_TIMEOUT_SECONDS``, only while the case carries its placeholder
# title), so a client's own timeout must exceed the ceiling + this + that + its
# network margin: the sum is ``config/turn_ceiling``'s nominal response bound,
# published as ``turnResponseBoundSeconds`` (#1905).
#
# Paid for by the LLM steps, not by the commit: ``spendable_turn_budget`` and
# ``backstop_turn_budget`` both subtract it, so a ladder that runs the budget
# down still leaves the commit its room, and ``worst_case_ladder_plan`` counts
# it when it reports whether a configuration fits.
#
# SIZED FROM MEASUREMENT, not chosen (#1882, R8): the turn's one commit, timed
# through the production wrapper over cases grown to 60 turns with the rows a
# turn carries (``tests/turn_commit_latency.py``), measured p99 185 ms on
# SQLite and 270-315 ms on PostgreSQL 16 under RLS; the worse p99 times a
# safety factor of 10 is 3.15 s, rounded up. The SQLite measurement
# (``tests/performance/test_turn_commit_latency.py``) fails the
# ``FM_BENCHMARK_ABSOLUTE`` nightly when a run's p99 exceeds this reserve, and a
# pull request when its p50 exceeds a calibrated regression anchor (#1902: under
# xdist a neighbour's fsync owns the p99, not the commit); the PostgreSQL twin
# prints its numbers and judges no clock. Re-measure before changing it.
TURN_COMMIT_RESERVE_SECONDS = 3.5


# Ceiling on the auto-titling attempt the turn route awaits after the commit.
# It sits on the turn's critical path (see ``title_generation``'s
# ``_auto_title_case_if_default`` for why), so it must never be able to hold a
# turn's answer open: the extractive path is ~1ms and the LLM path ~0.5-1.2s, and
# a titler that has stopped answering has to lose rather than delay the reply.
# Defined here, beside the commit reserve, because the two are the parts of a
# turn's response bound past its ceiling (``config/turn_ceiling``, #1905).
AUTO_TITLE_TIMEOUT_SECONDS = 15.0


class TurnDeadlineExceeded(Exception):
    """Too little of the turn's budget is left to start its commit (#1882).

    Raised by ``InvestigationService.commit_turn`` BEFORE the commit starts, so
    nothing of the turn is committed; the route answers it exactly as it
    answers a timeout of the preparation (504 ``REQUEST_TIMEOUT``).
    """

    def __init__(self, remaining: float, reserve: float) -> None:
        self.remaining = remaining
        self.reserve = reserve
        super().__init__(
            f"{remaining:.3f}s of the turn budget left, under the "
            f"{reserve:.3f}s commit reserve"
        )


# A SECOND, smaller reserve, used only by the retry ladder's backstop clamp.
#
# Two things bound an LLM attempt against the turn deadline, and their order
# matters. Each attempt of a routed walk runs on its own deadline, its
# provider's ``T`` clamped to the spendable budget (``ProviderRegistry.
# route_request``, #2983); the router's ``call_external`` around the walk and
# the retry ladder's ``wait_for`` around the call are both this backstop, the
# ladder's for the paths that reach a provider without the router.
#
# The ATTEMPT's deadline must win. When it is the one that fires, the timeout
# is raised inside the walk, recorded against the provider, and reaches
# ``call_external``, which RECORDS A CIRCUIT-BREAKER FAILURE. When the outer
# backstop fires first, the inner coroutine is cancelled instead:
# ``CancelledError`` is a ``BaseException``, so neither of ``call_external``'s
# handlers runs, nothing is recorded, and the breaker never opens — the turn is
# honest but the outage repeats at full cost on every subsequent turn, which is
# exactly the half of #1278 the deadline alone does not fix.
#
# Making the backstop reserve strictly SMALLER than the step reserve puts the
# backstop's deadline strictly LATER, so the attempt's deadline always gets
# there first and the backstop only ever fires on a call the router never
# bounded.
# The ordering is an invariant, not a coincidence, and is asserted in tests.
# Both subtract ``TURN_COMMIT_RESERVE_SECONDS`` as well, so the ordering is
# unchanged by it and neither clamp spends the commit's room.
TURN_BUDGET_BACKSTOP_RESERVE_SECONDS = 0.25


@contextmanager
def bind_turn_deadline(seconds: Optional[float]) -> Iterator[None]:
    """Bind a turn-wide deadline ``seconds`` from now, for the enclosed block.

    Bind this at the site that applies the turn-wide ``asyncio.wait_for`` and
    nowhere else: that site is the only one that knows both the ceiling and the
    instant the clock started, and deriving either independently re-creates the
    drift this module exists to remove.

    The deadline is computed BEFORE the ``wait_for`` starts, so it is a hair
    earlier than the instant the cancellation actually fires. That direction is
    deliberate — the ladder's view of the budget must never be more optimistic
    than the ceiling that will cancel it.

    ``seconds=None`` binds nothing and leaves any enclosing deadline in force,
    so a caller with no ceiling of its own does not silently clear one.
    """
    if seconds is None:
        yield
        return
    token = _turn_deadline.set(time.monotonic() + float(seconds))
    try:
        yield
    finally:
        _turn_deadline.reset(token)


@contextmanager
def hold_back_turn_budget(seconds: float) -> Iterator[None]:
    """Keep ``seconds`` of the bound turn for a step that runs after the block.

    Everything inside reads a deadline that much earlier, so each attempt's
    clamp and every affordability check leaves the later step its time. At
    most half of what is spendable is held back, so a short turn still runs
    the block. Inert outside a bound turn.
    """
    spendable = spendable_turn_budget()
    deadline = _turn_deadline.get()
    if spendable is None or deadline is None:
        yield
        return
    held = min(seconds, max(spendable, 0.0) / 2)
    token = _turn_deadline.set(deadline - held)
    held_token = _turn_held_back.set(True)
    try:
        yield
    finally:
        _turn_held_back.reset(held_token)
        _turn_deadline.reset(token)


def turn_budget_held_back() -> bool:
    """Whether part of the turn is held back for a later step, so a cut here
    can come from the hold and not from a turn that ran out."""
    return _turn_held_back.get()


def remaining_turn_budget() -> Optional[float]:
    """Seconds until the current turn's deadline, or ``None`` when unbound.

    May be negative: the deadline can pass while a caller is mid-decision, and
    reporting that honestly is more useful than clamping it to zero.
    """
    deadline = _turn_deadline.get()
    if deadline is None:
        return None
    return deadline - time.monotonic()


def spendable_turn_budget(reserve: Optional[float] = None) -> Optional[float]:
    """What is left of the turn that a step may actually spend, or ``None``.

    ``remaining_turn_budget()`` minus the step reserve and the commit reserve
    (``TURN_COMMIT_RESERVE_SECONDS``, read at call time: the time the turn's
    one commit needs after the last step, #1882). Apply the reserves here and
    only here — subtracting them a second time downstream would compound into
    a ceiling nobody configured.

    ``reserve=None`` reads ``TURN_BUDGET_RESERVE_SECONDS`` at CALL time rather
    than binding it as a default argument at import time. The difference is not
    cosmetic: a default argument freezes the value, so a test that scales the
    whole ladder down to sub-second timings cannot scale the reserve with it and
    silently measures a budget of zero — a ladder that refuses every attempt,
    which looks like the guard working and is not.
    """
    remaining = remaining_turn_budget()
    if remaining is None:
        return None
    if reserve is None:
        reserve = TURN_BUDGET_RESERVE_SECONDS
    return remaining - reserve - TURN_COMMIT_RESERVE_SECONDS


def backstop_turn_budget() -> Optional[float]:
    """The last-resort bound, deliberately LATER than any attempt's.

    See ``TURN_BUDGET_BACKSTOP_RESERVE_SECONDS``: a routed attempt is cut by
    its own deadline, which records the failure; this bounds the router's walk
    and the ladder's call, and only catches a call that reached a provider
    without going through the router. It leaves the commit reserve unspent too
    (#1882).
    """
    remaining = remaining_turn_budget()
    if remaining is None:
        return None
    return (
        remaining - TURN_BUDGET_BACKSTOP_RESERVE_SECONDS - TURN_COMMIT_RESERVE_SECONDS
    )


def check_commit_budget() -> None:
    """Refuse to start the turn's commit with less than its reserve left.

    The check ``InvestigationService.commit_turn`` makes before its one commit
    (#1882): the route's ``wait_for`` no longer covers the commit, so this is
    what keeps a turn whose preparation used up the budget from committing
    after the client has stopped waiting. Inert outside a bound turn
    (``remaining_turn_budget() is None``), like every other check here.

    Raises:
        TurnDeadlineExceeded: Less than ``TURN_COMMIT_RESERVE_SECONDS`` left.
    """
    remaining = remaining_turn_budget()
    if remaining is not None and remaining < TURN_COMMIT_RESERVE_SECONDS:
        raise TurnDeadlineExceeded(remaining, TURN_COMMIT_RESERVE_SECONDS)


def clamp_to_turn_budget(timeout: float) -> float:
    """Bound one direct provider call's timeout by what is left of the turn.

    Applied to the tool loop's refusal re-issue on a dedicated DA provider,
    which reaches its provider without the router (a routed attempt clamps its
    own deadline, ``ProviderRegistry.route_request``, #2983).

    Returns ``timeout`` unchanged outside a bound turn. Never returns a
    negative value: a spent budget yields ``0.0``, which ``asyncio.wait_for``
    turns into an immediate timeout.
    """
    spendable = spendable_turn_budget()
    if spendable is None:
        return timeout
    return max(0.0, min(timeout, spendable))


def can_afford_next_attempt(
    spendable: Optional[float],
    backoff_seconds: float,
    attempt_seconds: float,
) -> bool:
    """Whether one backoff plus one attempt of ``attempt_seconds`` still fits.

    ``spendable is None`` means no turn-wide ceiling is in force, so everything
    fits — that is what preserves the pre-existing behaviour of every caller
    outside a bound turn.

    ``attempt_seconds`` is an ESTIMATE and is allowed to be wrong: it is what
    keeps the ladder from spending its whole budget on attempts it can already
    tell will not complete. It is not what makes the invariant hold — clamping
    each attempt to the spendable budget is (see ``LLMErrorHandler.with_retry``),
    which is why an under-estimate degrades the ladder's efficiency rather than
    its correctness.
    """
    if spendable is None:
        return True
    return spendable >= backoff_seconds + attempt_seconds


@dataclass(frozen=True)
class LadderPlan:
    """What a turn budget buys from the retry ladder at a given attempt cost."""

    attempts: int
    """Provider-contacting attempts the turn budget affords. Normally >= 1 — a
    turn always makes one attempt, clamped to whatever budget it has — and 0
    only when there is no budget left to clamp to."""

    paid_attempts: int
    """Provider-contacting attempts the ladder would make with unlimited
    budget."""

    afforded_seconds: float
    """Wall clock the afforded attempts and the backoffs between them cost."""

    full_ladder_seconds: float
    """Wall clock the whole ladder costs — every paid attempt plus EVERY
    backoff, including the one before the attempt the circuit breaker
    short-circuits."""

    commit_reserve_seconds: float
    """The end of the turn budget kept back for the turn's one commit
    (``TURN_COMMIT_RESERVE_SECONDS``, #1882): the ladder never spends it."""

    fits: bool
    """Whether the whole ladder completes inside the turn budget, its commit
    reserve left unspent. False means
    the two timeouts are configured incoherently: the deadline-aware ladder
    keeps the turn honest by cutting attempts short, but the operator is
    getting fewer retries than the retry configuration says.

    Scoped to ONE ladder against a FRESH turn budget, which is the question an
    operator can act on — it is a property of the two settings and nothing
    else. A turn runs several LLM calls, and a later ladder sees only what the
    earlier ones left, so ``True`` is not a promise that every ladder in a turn
    gets its full length. It is a promise that the configuration is not itself
    the reason one is cut short."""


def worst_case_ladder_plan(
    *,
    agent_timeout: float,
    attempt_seconds: float,
    paid_attempts: int,
    backoffs: Sequence[float],
    reserve: Optional[float] = None,
    commit_reserve: Optional[float] = None,
) -> LadderPlan:
    """Model the retry ladder against a turn budget, for reporting a config.

    ``attempt_seconds`` is the WORST-CASE cost of one attempt — the LLM request
    timeout for the resolved provider — because the failure this budgets for is
    a provider that hangs. A provider that fails fast costs a fraction of it and
    is never the configuration that breaches.

    ``paid_attempts`` is how many attempts actually reach a provider, which is
    NOT ``retries + 1``: the router's circuit breaker opens at its own
    threshold and short-circuits the rest of the ladder in microseconds. With
    the shipped ``max_retries=3`` and ``circuit_breaker_threshold=3`` that is 3
    paid attempts and 4 backoff-separated iterations, so the status-shaped
    ladder costs ``3T + (2 + 4 + 8) = 3T + 14`` — the eight seconds ARE spent,
    before the attempt the breaker refuses. A deadline-shaped failure's ladder
    (``max_deadline_retries=1``, #1294) is 2 paid attempts and one backoff,
    ``2T + 2``. That counts the attempts of a ladder the breaker cuts: a
    ladder with a throttle 429 (#2793) or a caller remedy (#2858) in it, which
    the breaker does not count, can send one more, refused by the turn budget
    when it would not fit.
    Callers pass both numbers rather than having them assumed here,
    so the coupling to the breaker threshold is visible at the call site
    instead of hidden in this arithmetic (``config/retry_budget``).

    Returns the plan the deadline-aware ladder would follow, using the same
    ``can_afford_next_attempt`` predicate the running ladder uses, so the report
    and the runtime cannot drift apart. Like the running budget, it leaves the
    commit reserve (``TURN_COMMIT_RESERVE_SECONDS``, read at call time) unspent
    (#1882).
    """
    if reserve is None:
        reserve = TURN_BUDGET_RESERVE_SECONDS
    if commit_reserve is None:
        commit_reserve = TURN_COMMIT_RESERVE_SECONDS
    spendable = agent_timeout - reserve - commit_reserve

    full = float(attempt_seconds) * paid_attempts + float(sum(backoffs))

    if spendable <= 0:
        # No room even to begin. Unreachable from configuration alone —
        # ``agent_request_timeout`` is constrained ``ge=30`` — but modelled
        # rather than assumed away, because the running ladder refuses the same
        # way when an EARLIER ladder in the same turn has already spent the
        # budget, and a report that claimed one attempt there would be wrong.
        return LadderPlan(
            attempts=0,
            paid_attempts=paid_attempts,
            afforded_seconds=0.0,
            full_ladder_seconds=full,
            commit_reserve_seconds=commit_reserve,
            fits=False,
        )

    # The first attempt is otherwise never refused. Refusing it would fail a
    # turn against a perfectly healthy provider the moment a single request
    # timeout exceeds the turn budget, which is a configuration to warn about,
    # not one to break. It is clamped instead (``with_retry`` clamps for real).
    attempts = 1
    spent = min(attempt_seconds, spendable)

    for backoff in backoffs:
        if attempts >= paid_attempts:
            # Beyond this point the breaker answers instead of a provider, so
            # the remaining iterations cost their backoff and nothing else.
            break
        if not can_afford_next_attempt(spendable - spent, backoff, attempt_seconds):
            break
        spent += backoff + attempt_seconds
        attempts += 1

    return LadderPlan(
        attempts=attempts,
        paid_attempts=paid_attempts,
        afforded_seconds=spent,
        full_ladder_seconds=full,
        commit_reserve_seconds=commit_reserve,
        fits=full + reserve + commit_reserve <= agent_timeout,
    )
