"""A cancellation of the whole loop during a worker's spawn neither hangs the
loop's end nor leaves a worker alive (#3232).

``asyncio.run`` cancels every task when its main returns, the spawn's own and
its transport's pipe-connecting one included; CPython 3.11 then waits forever
for pipes it never connected. The spawn must end however often its caller is
cancelled meanwhile, and only its own cancellation may cut it short. Each sweep
runs in a child interpreter under a bound, so a hang fails its test instead of
hanging the suite.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

import faultmaven
from faultmaven.infrastructure import query_embedder, worker_process

pytestmark = pytest.mark.unit

#: Ends the loop n steps after the call, for every n from 0 to three past the
#: first at which ``create_subprocess_exec`` had returned. For ``run-cancelled``
#: the caller is then cancelled on every loop pass, as an anyio scope does.
_SWEEP = """
import asyncio, itertools, sys
from faultmaven.infrastructure import query_embedder, worker_process

worker, spawn, spawned = sys.argv[2], asyncio.create_subprocess_exec, []

async def recorded(*args, **kwargs):
    spawned.append(await spawn(*args, **kwargs))
    return spawned[-1]

asyncio.create_subprocess_exec = recorded
query_embedder._QUERY_WORKER = worker
limits = dict(memory_bytes=1 << 30, cpu_seconds=60, output_limit_bytes=1024)

def cancel_every_pass(call):
    if not call.done():
        call.cancel()
        call.get_loop().call_soon(cancel_every_pass, call)

async def main(steps):
    if sys.argv[1] == "query-worker":
        call = query_embedder.QueryWorker(asyncio.get_running_loop()).started()
    else:
        call = asyncio.ensure_future(worker_process.run(worker, {}, **limits))
    for _ in range(steps):
        await asyncio.sleep(0)
    if sys.argv[1] == "run-cancelled":
        cancel_every_pass(call)
    return bool(spawned)

past = 0
for steps in itertools.count():
    print("ending the loop at step", steps, flush=True)
    past += asyncio.run(main(steps))
    if past > 3:
        break
print("swept")
"""


def _alive(marker: str) -> list[int]:
    found = []
    for entry in Path("/proc").glob("[0-9]*"):
        try:
            if marker.encode() in (entry / "cmdline").read_bytes():
                found.append(int(entry.name))
        except OSError:
            pass  # it ended meanwhile
    return found


@pytest.mark.parametrize("spawner", ["run", "run-cancelled", "query-worker"])
def test_a_loop_ending_at_any_step_of_a_spawn_ends_and_leaves_no_worker(
    tmp_path, spawner
):
    worker = f"sleeper_{uuid.uuid4().hex}"
    (tmp_path / f"{worker}.py").write_text("import time; time.sleep(600)")
    root = Path(faultmaven.__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": f"{root}{os.pathsep}{tmp_path}"}
    command = [sys.executable, "-c", _SWEEP, spawner, worker]
    try:
        # The timeout only turns a hang into a failure.
        swept = subprocess.run(
            command, env=env, capture_output=True, text=True, timeout=60
        )
        assert swept.stdout.endswith("swept\n"), swept.stdout + swept.stderr
        assert _alive(worker) == [], swept.stdout
    except subprocess.TimeoutExpired as e:
        pytest.fail(f"the loop never ended: {(e.stdout or b'').decode()[-40:]}")
    finally:
        for pid in _alive(worker):
            os.kill(pid, signal.SIGKILL)


@pytest.fixture
async def slow_spawn(monkeypatch):
    """The processes spawned, each a sleeper handed over once ``connected``."""
    spawn, spawned, connected = asyncio.create_subprocess_exec, [], asyncio.Event()

    async def connects_later(*args, **kwargs):
        sleeper = (sys.executable, "-c", "import time; time.sleep(600)")
        spawned.append(await spawn(*sleeper, **kwargs))
        await connected.wait()
        return spawned[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", connects_later)
    yield spawned, connected
    for proc in spawned:
        if proc.returncode is None:
            proc.kill()
            await proc.communicate()


async def test_a_query_worker_cancelled_mid_spawn_is_reaped_quietly(
    monkeypatch, caplog, slow_spawn
):
    """No backoff, no warning, and no line on a stderr it does not have."""
    spawned, connected = slow_spawn
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(query_embedder, "_QUERY_WORKER", "any.module")
    worker = query_embedder.QueryWorker(asyncio.get_running_loop())
    start = worker.started()
    while not spawned:
        await asyncio.sleep(0)
    start.cancel()
    asyncio.get_running_loop().call_soon(connected.set)
    with pytest.raises(asyncio.CancelledError):
        await start
    assert spawned[0].returncode == -signal.SIGKILL
    assert worker._respawn is None and worker.backoff == 0.0
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert "stderr" not in caplog.text


async def test_no_number_of_caller_cancellations_cancels_the_spawn(
    monkeypatch, slow_spawn
):
    """However long they last: the loop's clock, which times the re-cancel, moves
    an hour on before each, so none depends on the machine's speed."""
    spawned, connected = slow_spawn
    loop, hours = asyncio.get_running_loop(), 0
    clock = loop.time
    monkeypatch.setattr(loop, "time", lambda: clock() + 3600 * hours)
    limits = {"memory_bytes": 1 << 30, "cpu_seconds": 60, "output_limit_bytes": 1024}
    call = asyncio.ensure_future(worker_process.run("any.module", {}, **limits))
    while not spawned:
        await asyncio.sleep(0)
    for hours in range(1, 201):
        call.cancel()
        await asyncio.sleep(0)
    assert not call.done(), "the spawn was cut short"
    connected.set()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert spawned[0].returncode == -signal.SIGKILL
