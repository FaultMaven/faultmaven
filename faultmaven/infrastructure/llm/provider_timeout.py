"""One provider's request timeout ``T``: the one resolver (#2983), and the
longer time one step may ask for its calls (#3625).

Shared by the client a provider is built with (``ProviderRegistry``), the
deadline each attempt of a routed walk runs under (``route_request``) and the
retry-ladder report (``config/retry_budget``). Its own module because the
router imports the registry, so the registry cannot import a resolver from it.
"""

import contextvars
import os
from contextlib import contextmanager
from typing import Iterator, Optional

from faultmaven.config.settings import get_settings

_least_call_time: contextvars.ContextVar[float] = contextvars.ContextVar(
    "least_call_time", default=0.0
)


def provider_timeout(name: Optional[str], settings=None) -> float:
    """``name``'s request timeout in seconds, from ``settings`` (else the live ones).

    An explicit ``LLM_PROVIDER_TIMEOUT_OVERRIDES`` entry is that provider's
    ``T``, below the base as well as above it; otherwise the base,
    ``LLM_REQUEST_TIMEOUT`` (else ``LLMSettings.request_timeout``). An override
    ``<= 0`` is refused when the settings load.
    """
    llm = (settings if settings is not None else get_settings()).llm
    overrides = llm.provider_timeout_overrides or {}
    if name and name in overrides:
        return float(overrides[name])
    return float(os.getenv("LLM_REQUEST_TIMEOUT", str(llm.request_timeout)))


@contextmanager
def allow_call_time(seconds: float) -> Iterator[None]:
    """Give each model call in the block at least ``seconds``, for a step whose
    calls are known to run longer than the base timeout (#3625). The turn's
    budget still clamps each one."""
    token = _least_call_time.set(seconds)
    try:
        yield
    finally:
        _least_call_time.reset(token)


def client_timeout(configured: float) -> float:
    """What a client built with ``configured`` seconds allows this call. Never
    less than the attempt's own deadline, which is the one that decides."""
    return max(configured, _least_call_time.get())


def attempt_seconds(name: Optional[str], settings=None) -> float:
    """What one attempt on ``name`` may take: ``provider_timeout``, or the time
    ``allow_call_time`` asks for when that is longer. An explicit override is
    the operator's decision for that provider, so it is kept as it is."""
    own = provider_timeout(name, settings)
    llm = (settings if settings is not None else get_settings()).llm
    if name and name in (llm.provider_timeout_overrides or {}):
        return own
    return max(own, _least_call_time.get())
