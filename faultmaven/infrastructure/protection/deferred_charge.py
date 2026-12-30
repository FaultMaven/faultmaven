"""A rate-limit charge the limiter leaves for the route to settle.

A turn sent under an ``Idempotency-Key`` may be the first ask, which runs an LLM,
or a client asking again about a turn already running or already committed, which
runs nothing. Only the turn route can tell which: a key seen before can belong to
a turn that failed and will run again, and a turn running when the limiter looks
can be over by the time the request's body has arrived.

So ``RateLimitMiddleware`` counts a keyed turn as an ordinary write and leaves its
costly charge here. The route settles it after its replay and in-progress answers
and before anything of the turn runs, so asking again does not cost what running
does, and no turn runs uncharged.
"""

from typing import Awaitable, Callable, Optional

from fastapi import HTTPException, Request, Response


class DeferredCharge:
    """One request's unsettled charge, on ``request.state.deferred_charge``."""

    def __init__(self, settle: Callable[[], Awaitable[Optional[Response]]]):
        """``settle`` charges it, and returns the refusal or ``None``."""
        self._settle = settle
        self.refusal: Optional[Response] = None

    async def charge(self) -> None:
        self.refusal = await self._settle()
        if self.refusal is not None:
            # Ends the route. The middleware answers with ``refusal`` in place of
            # this, so the client gets the answer it gives on every other route.
            raise HTTPException(status_code=429)


async def charge_deferred_cost(request: Request) -> None:
    """Settle this request's deferred charge, or end the request refused.

    A no-op when there is none: a turn without a key is charged in full before
    the route, and rate limiting may be off.
    """
    deferred = getattr(request.state, "deferred_charge", None)
    if isinstance(deferred, DeferredCharge):
        await deferred.charge()
