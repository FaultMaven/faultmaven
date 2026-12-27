"""A cancellation of the whole loop during a worker's spawn neither hangs the
loop's end nor leaves a worker alive (#3232).

``asyncio.run`` cancels every task when its main returns, the spawn's own and
its transport's pipe-connecting one included; CPython 3.11 then waits forever
for pipes it never connected. Each sweep runs in a child interpreter under a
bound, so a hang fails its test instead of hanging the suite.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

import faultmaven
from faultmaven.infrastructure import query_embedder

pytestmark = pytest.mark.unit

#: Ends the loop n steps after the call, for every n from 0 to three past the
#: first at which ``create_subprocess_exec`` had returned.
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

async def main(steps):
    if sys.argv[1] == "run":
        call = asyncio.ensure_future(worker_process.run(worker, {}, **limits))
    else:
        call = query_embedder.QueryWorker(asyncio.get_running_loop()).started()
    for _ in range(steps):
        await asyncio.sleep(0)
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


@pytest.mark.parametrize("spawner", ["run", "query-worker"])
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


async def test_a_query_worker_cancelled_mid_spawn_has_no_backoff(monkeypatch):
    spawn, spawned, connected = asyncio.create_subprocess_exec, [], asyncio.Event()

    async def connects_later(*args, **kwargs):
        sleeper = (sys.executable, "-c", "import time; time.sleep(600)")
        spawned.append(await spawn(*sleeper, **kwargs))
        await connected.wait()
        return spawned[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", connects_later)
    monkeypatch.setattr(query_embedder, "_QUERY_WORKER", "any.module")
    worker = query_embedder.QueryWorker(asyncio.get_running_loop())
    start = worker.started()
    while not spawned:
        await asyncio.sleep(0)
    start.cancel()
    asyncio.get_running_loop().call_soon(connected.set)
    try:
        with pytest.raises(asyncio.CancelledError):
            await start
        assert spawned[0].returncode == -signal.SIGKILL
        assert worker._respawn is None and worker.backoff == 0.0
    finally:
        if spawned[0].returncode is None:
            spawned[0].kill()
            await spawned[0].communicate()
