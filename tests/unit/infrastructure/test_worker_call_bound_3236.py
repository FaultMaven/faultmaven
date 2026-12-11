"""A phased worker's call has one wall bound, the sum of its steps'
allowances, and only the work has a bound of its own (#3236).

A start costs a fixed amount of CPU; its wall time is that cost over whatever
share the host gives it, foreign load included. A bound on the start alone
therefore measured the host and refused calls whose whole bound had room.
Each end below is asserted with its reap and the expiry's log line, which
names the CPU the worker had used.
"""

import asyncio
import logging
import os
import re
import resource

import pytest

from faultmaven.infrastructure import worker_process
from tests.unit.infrastructure import start_stubs_3236 as stubs

pytestmark = pytest.mark.unit

_MEMORY = 512 * 1024 * 1024
_OUTPUT = 1024 * 1024
_EXPIRY = re.compile(
    r"Worker \S+ passed the (call|work) bound in its (\w+) step, "
    r"having used (\d+\.\d\d|unknown) s of CPU"
)


async def _run(monkeypatch, mode: str, phases, seconds: float = 0.0):
    monkeypatch.setenv("FM_START_STUB", mode)
    monkeypatch.setenv("FM_START_STUB_SECONDS", str(seconds))
    monkeypatch.setenv("FM_START_STUB_PARENT", str(os.getpid()))
    return await worker_process.run(
        stubs.__name__,
        {},
        memory_bytes=_MEMORY,
        cpu_seconds=60,
        output_limit_bytes=_OUTPUT,
        phases=phases,
    )


def _expiry(caplog) -> tuple:
    lines = [m for m in caplog.messages if _EXPIRY.search(m)]
    assert len(lines) == 1, caplog.messages
    bound, step, cpu = _EXPIRY.search(lines[0]).groups()
    return bound, step, None if cpu == "unknown" else float(cpu)


async def test_a_start_slower_than_its_allowance_answers(monkeypatch, caplog):
    end = await _run(
        monkeypatch, "slow", worker_process.Phases(0.5, 3.0, 1.0, 3.0), seconds=1.5
    )

    assert end.result == ["answered"]
    assert end.timed_out is False and end.bound is None
    assert not [m for m in caplog.messages if _EXPIRY.search(m)]


async def test_a_start_that_hangs_is_ended_at_the_call_bound(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=worker_process.__name__)

    end = await _run(monkeypatch, "hang", worker_process.Phases(0.5, 0.2, 0.2, 0.2))

    assert (end.timed_out, end.phase, end.bound) == (True, "start", "call")
    bound, step, cpu = _expiry(caplog)
    assert (bound, step) == ("call", "start")
    assert cpu is not None and cpu < 0.5, "a hung start used about no CPU"


async def test_a_start_that_spins_is_ended_at_the_call_bound(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=worker_process.__name__)

    end = await _run(monkeypatch, "spin", worker_process.Phases(1.0, 0.2, 0.2, 0.2))

    assert (end.timed_out, end.phase, end.bound) == (True, "start", "call")
    bound, step, cpu = _expiry(caplog)
    assert (bound, step) == ("call", "start")
    assert cpu is not None and cpu > 0.0


async def test_the_work_s_own_bound_still_ends_it(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=worker_process.__name__)

    end = await _run(
        monkeypatch, "slow_work", worker_process.Phases(10.0, 1.0, 0.5, 1.0), 3600
    )

    assert (end.timed_out, end.phase, end.bound) == (True, "work", "work")
    assert _expiry(caplog)[:2] == ("work", "work")


async def test_the_call_bound_in_the_work_is_not_the_work_s_verdict(
    monkeypatch, caplog
):
    """A slow start leaves the work less than its own bound: the call's bound
    ends it, and says so, since a caller reads the work's own as the work's
    verdict (Tier 1's ``timeout_fallback``). The call's bound is 8.4 s; the
    work's own could pass no sooner than 1.5 + 8 s."""
    caplog.set_level(logging.WARNING, logger=worker_process.__name__)

    end = await _run(
        monkeypatch, "slow_both", worker_process.Phases(0.2, 0.1, 8.0, 0.1), 1.5
    )

    assert (end.timed_out, end.phase, end.bound) == (True, "work", "call")
    assert _expiry(caplog)[:2] == ("call", "work")


def test_the_cpu_read_counts_a_process_s_cpu_time():
    before = worker_process._cpu_seconds(os.getpid())
    start = resource.getrusage(resource.RUSAGE_SELF).ru_utime
    while resource.getrusage(resource.RUSAGE_SELF).ru_utime - start < 0.3:
        pass
    after = worker_process._cpu_seconds(os.getpid())

    assert before is not None and after is not None
    assert after - before >= 0.25


def test_the_cpu_read_of_no_process_is_unknown():
    assert worker_process._cpu_seconds(2**22 + 12345) is None


@pytest.mark.parametrize(
    "phases",
    [
        # The work's own deadline (its start + 1 s) is before the call's (8 s)
        # unless the start takes 7 s.
        pytest.param(worker_process.Phases(5.0, 1.0, 1.0, 1.0), id="work-first"),
        # The call's (3 s from the spawn) is before the work's own (3 s from
        # the work's start, which comes after the spawn), always.
        pytest.param(worker_process.Phases(0.0, 0.0, 3.0, 0.0), id="call-first"),
    ],
)
async def test_two_bounds_due_in_one_stalled_pass_are_named_by_the_earlier(
    monkeypatch, phases
):
    """A loop that stalls past both deadlines sees both expired at once: the
    one that fell due first names the end."""
    import time

    made = []
    real_timeout, real_step = asyncio.timeout, worker_process._step

    def recording(delay):
        made.append(real_timeout(delay))
        return made[-1]

    async def stalling(proc, request_bytes, seen, limit, report):
        if report == "done":
            call, own = made[0], made[-1]
            expected.append("work" if own.when() <= call.when() else "call")
            loop = asyncio.get_running_loop()
            time.sleep(max(call.when(), own.when()) - loop.time() + 0.2)
        return await real_step(proc, request_bytes, seen, limit, report)

    expected: list = []
    monkeypatch.setattr(asyncio, "timeout", recording)
    monkeypatch.setattr(worker_process, "_step", stalling)

    end = await _run(monkeypatch, "slow_work", phases, 3600)

    assert end.timed_out is True and [end.bound] == expected
