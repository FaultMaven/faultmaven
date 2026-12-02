"""A cancellation during a worker's spawn leaves no worker unreaped and no
caller waiting forever (#3232).

The spawn is a stub that starts a real process, then waits on ``connected``
as CPython's transport waits on its pipes. Cancelled there, it either raises
(the process left running) or, as CPython 3.11 can, waits on the transport
forever. ``worker_process.run`` must let the spawn finish, reap the process,
and re-raise the cancellation, so the runbook gate's slot is released.
"""

from __future__ import annotations

import asyncio
import signal
import sys
from types import SimpleNamespace

import pytest

from faultmaven.infrastructure import worker_process
from faultmaven.modules.knowledge.domain.services import runbook_gate

pytestmark = pytest.mark.unit


#: Any bounds: the stub spawn never runs the module.
_LIMITS = {"memory_bytes": 1 << 30, "cpu_seconds": 60, "output_limit_bytes": 1024}


def _spawn_stub(
    monkeypatch, hangs_when_cancelled: bool, fails_with: Exception | None = None
) -> SimpleNamespace:
    """The stub's spawned processes; ``started`` once one runs, ``connected``
    to end its connection, ``reached`` once a cancellation reached it, and
    ``transport_waited`` to free it from waiting on the transport. With
    ``fails_with``, the spawn starts nothing and raises it once connected."""
    loop = asyncio.get_running_loop()
    stub = SimpleNamespace(spawned=[], connected=asyncio.Event())
    stub.started, stub.reached, stub.transport_waited = (
        loop.create_future() for _ in range(3)
    )
    real, pipe = asyncio.create_subprocess_exec, asyncio.subprocess.PIPE

    async def spawn(*args, **kwargs):
        sleeper = "import time; time.sleep(600)"
        if fails_with is None:
            stub.spawned.append(
                await real(
                    sys.executable, "-c", sleeper, stdin=pipe, stdout=pipe, stderr=pipe
                )
            )
        stub.started.set_result(None)
        try:
            await stub.connected.wait()
        except asyncio.CancelledError:
            stub.reached.set_result(None)
            if hangs_when_cancelled:
                await stub.transport_waited
            raise
        if fails_with is not None:
            raise fails_with
        return stub.spawned[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    return stub


async def _ended(stub: SimpleNamespace, call: asyncio.Future) -> None:
    """Free a hung spawn, end the call and kill whatever it left running."""
    if not stub.transport_waited.done():
        stub.transport_waited.set_result(None)
    await asyncio.gather(call, return_exceptions=True)
    for proc in stub.spawned:
        if proc.returncode is None:
            proc.kill()
            await proc.communicate()


async def test_a_run_cancelled_mid_spawn_reaps_its_worker_and_is_cancelled(
    monkeypatch,
):
    stub = _spawn_stub(monkeypatch, hangs_when_cancelled=False)
    before = asyncio.all_tasks()
    call = asyncio.ensure_future(worker_process.run("any.module", {}, **_LIMITS))
    try:
        await stub.started
        call.cancel()
        stub.connected.set()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert len(stub.spawned) == 1
        killed = stub.spawned[0].returncode == -signal.SIGKILL
        assert killed, "the worker was left running"
        assert asyncio.all_tasks() - before == set()
    finally:
        await _ended(stub, call)


async def test_a_gate_check_cancelled_mid_spawn_releases_its_slot(monkeypatch):
    monkeypatch.setattr(runbook_gate, "_gate_slots_state", None)
    monkeypatch.setattr(runbook_gate, "GATE_SLOTS", 1)
    stub = _spawn_stub(monkeypatch, hangs_when_cancelled=True)
    assert runbook_gate._gate_slots().locked() is False
    call = asyncio.ensure_future(
        runbook_gate.avalidate_and_score("body", principal="user-7")
    )
    try:
        await stub.started
        call.cancel()
        stub.connected.set()
        await asyncio.wait({call, stub.reached}, return_when=asyncio.FIRST_COMPLETED)
        held = runbook_gate._gate_slots().locked()
        assert not held, "the cancelled check holds its slot: its spawn waits forever"
        assert call.cancelled()
        assert stub.spawned[0].returncode == -signal.SIGKILL
    finally:
        await _ended(stub, call)


@pytest.mark.parametrize(
    "error",
    [OSError("no such file"), RuntimeError("get_child_watcher() is not activated")],
    ids=["os-error", "other-error"],
)
async def test_a_cancellation_pending_when_the_spawn_fails_is_raised(
    monkeypatch, caplog, error
):
    """Never ``WorkerNotStarted`` nor the spawn's error: a timeout above reads
    only its own cancellation. The spawn's error is logged."""
    stub = _spawn_stub(monkeypatch, hangs_when_cancelled=False, fails_with=error)
    call = asyncio.ensure_future(worker_process.run("any.module", {}, **_LIMITS))
    try:
        await stub.started
        call.cancel()
        stub.connected.set()
        with pytest.raises(asyncio.CancelledError):
            await call
        (logged,) = [r for r in caplog.records if "failed to start" in r.message]
        assert logged.levelname == "WARNING" and type(error).__name__ in logged.message
    finally:
        await _ended(stub, call)


async def test_two_cancellations_mid_spawn_reap_the_worker_and_raise_once(
    monkeypatch,
):
    """The caller sees one ``CancelledError``, none left to land after it. A
    cancellation during ``_reap`` is pinned by #2153's
    ``test_a_second_cancellation_still_waits_for_the_reap``."""
    stub = _spawn_stub(monkeypatch, hangs_when_cancelled=False)
    before, seen = asyncio.all_tasks(), []
    ran, after = asyncio.Event(), asyncio.Event()

    async def caller() -> None:
        for step in (lambda: worker_process.run("m", {}, **_LIMITS), after.wait):
            try:
                await step()
            except asyncio.CancelledError:
                seen.append("cancelled")
            ran.set()

    call = asyncio.ensure_future(caller())
    try:
        await stub.started
        for _ in range(2):
            call.cancel()
            await asyncio.sleep(0)  # the call takes each cancellation in turn
        stub.connected.set()
        await ran.wait()
        after.set()
        await call
        assert seen == ["cancelled"], "the caller saw each cancellation"
        assert not stub.reached.done(), "a cancellation reached the spawn"
        assert stub.spawned[0].returncode == -signal.SIGKILL
        assert asyncio.all_tasks() - before == set()
    finally:
        await _ended(stub, call)


_REAP = worker_process._reap


async def _reap_raises(proc, *args) -> None:
    await _REAP(proc, *args)
    raise RuntimeError("the reap failed")


@pytest.mark.parametrize("end", ["spawned", "os-error", "reap-raises"])
async def test_a_timeout_firing_mid_spawn_is_a_timeout_error(monkeypatch, end):
    """The enclosing ``asyncio.timeout`` reads its own expiry, whatever the
    spawn or the reap ended in, and leaves no cancel request behind."""
    error = OSError("no such file") if end == "os-error" else None
    stub = _spawn_stub(monkeypatch, hangs_when_cancelled=False, fails_with=error)
    if end == "reap-raises":
        monkeypatch.setattr(worker_process, "_reap", _reap_raises)
    bound: list = []

    async def timed() -> int:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(None) as deadline:
                bound.append(deadline)
                await worker_process.run("any.module", {}, **_LIMITS)
        return asyncio.current_task().cancelling()

    call = asyncio.ensure_future(timed())
    try:
        await stub.started
        bound[0].reschedule(asyncio.get_running_loop().time())  # fires next step
        await asyncio.sleep(0)
        stub.connected.set()
        assert await call == 0
        assert all(p.returncode == -signal.SIGKILL for p in stub.spawned)
    finally:
        await _ended(stub, call)
