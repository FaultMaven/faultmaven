"""Query embeds in the serving process's one long-lived query worker
(Principle 14, #2905).

The serving process never loads BGE-M3: a ``QueryWorker`` per event loop
holds one ``query_worker`` process, which loads it once and answers one query
at a time. Each exchange is a task the ``QueryWorker`` owns: it takes the
lock, waits for ``ready``, writes the request, reads the answer and decodes
the vector (1024 finite float32) before the lock frees, all under the
caller's deadline. The caller awaits it shielded, so a caller cancelled leaves
it to that deadline, and an answer always reaches the exchange that asked. Past the deadline while
waiting for the lock or for a load, the query refuses and the load goes on;
past it while the worker holds the query, the worker is killed and reaped
before the lock frees, and a respawn follows a backoff (1 s, doubling to 60 s,
reset by a good answer) during which queries refuse. A start passing
``QUERY_START_SECONDS``, a load failure, an exit, or an answer malformed,
mismatched or past its limit ends the worker, and the next query starts one.
"""

import asyncio
import base64
import itertools
import json
import logging
import os
import signal
import sys
import time
from typing import Any, List, Optional

from faultmaven.infrastructure import index_slot, query_worker, worker_process
from faultmaven.infrastructure.encode_worker import MODEL_NOT_LOADED

logger = logging.getLogger(__name__)

#: Spawn to ``ready``: four serving processes' workers loading at once took
#: 25.6-27.9 s each, measured in the image at 2 CPUs (#2905).
QUERY_START_SECONDS = 60.0

#: The respawn's backoff after a deadline kill: the first, and its ceiling.
QUERY_BACKOFF_FIRST_SECONDS = 1.0
QUERY_BACKOFF_MAX_SECONDS = 60.0

#: What the parent reads for one exchange: the answer (a vector's base64 is
#: 5,464 bytes) and any log records.
QUERY_OUTPUT_LIMIT_BYTES = 64 * 1024

#: The parent's hold of an answer per byte of that limit: its line (1), its
#: parse, ASCII over-allocated by a quarter (1.25), and the vector decoded and
#: listed, 37 KiB, within one limit (1): 3.25, rounded up.
QUERY_ANSWER_HOLD = 4

#: The most of a query sent: 32 characters a token over ``QUERY_MAX_TOKENS``,
#: twice the longest piece in BGE-M3's vocabulary (16). Only runs the
#: tokenizer collapses (whitespace, control or unknown characters) fit fewer
#: tokens in it.
QUERY_SENT_MAX_CHARS = 8192

#: The request as the parent holds it: its line as text and as UTF-8, each at
#: most 6 bytes a character (a control character's escape).
QUERY_REQUEST_BYTES = 2 * 6 * QUERY_SENT_MAX_CHARS

#: ``RLIMIT_AS`` of the query worker: 1.5 x its VmPeak at ``QUERY_MAX_TOKENS``,
#: rounded up to 256 MiB. Measured in the image (#2905): 3,883 MiB at 2 CPUs,
#: 4,359 MiB with no CPU quota (4 threads).
QUERY_MEMORY_BYTES = 6656 * 1024 * 1024

#: What a caller waits past its deadline for the exchange's own end: a kill's
#: reap (4-8 ms measured for an encode worker, #2851).
QUERY_REAP_SECONDS = 1.0

#: The query worker. Always this value: tests point it at one of their own.
_QUERY_WORKER = query_worker.__name__


class QueryEmbedTimeout(Exception):
    """The query's deadline passed: waiting, loading, in a backoff or in the
    worker."""


class QueryEmbedUnavailable(Exception):
    """The worker could not start or load, exited, or answered out of shape."""


async def _spawn(module: str, start: dict) -> "asyncio.subprocess.Process":
    """The one spawn of a query worker: ``python -m module``, its start line
    written. Raises ``OSError`` when it cannot start."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        module,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        cwd=worker_process._PACKAGE_ROOT,
        limit=QUERY_OUTPUT_LIMIT_BYTES,
    )
    proc.stdin.write(json.dumps(start).encode("ascii") + b"\n")
    return proc


class QueryWorker:
    """One event loop's query worker and the one exchange it runs at a time."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.backoff = 0.0  # the last kill's; 0 after a good answer
        self.max_tokens = 0  # the bound sent at the start
        self._lock = asyncio.Lock()
        self._start: Optional[asyncio.Future] = None
        self._respawn: Optional[asyncio.TimerHandle] = None
        self._respawn_at = 0.0
        self._ids = itertools.count(1)
        self._tasks: set = set()
        self._received = 0

    def _own(self, coro: Any) -> asyncio.Task:
        task = self.loop.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._settled)
        return task

    def _settled(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled():
            task.exception()  # its caller may be gone: retrieved here

    async def embed(self, text: str, timeout: float) -> List[float]:
        deadline = self.loop.time() + timeout
        exchange = self._own(self._exchange(text, deadline))
        try:
            bound = timeout + QUERY_REAP_SECONDS
            return await asyncio.wait_for(asyncio.shield(exchange), bound)
        except TimeoutError:
            raise QueryEmbedTimeout("the query's deadline passed") from None

    def started(self) -> "asyncio.Future":
        """The start in flight, or a new one: spawn to ``ready``."""
        if self._start is None:
            self._start = self._own(self._started())
        return self._start

    async def _started(self) -> "asyncio.subprocess.Process":
        from faultmaven.infrastructure.embedding_guard import QUERY_MAX_TOKENS

        self.max_tokens = QUERY_MAX_TOKENS
        start = {
            "parent_pid": os.getpid(),
            "memory_bytes": QUERY_MEMORY_BYTES,
            "threads": index_slot.encode_threads(),
            "log_level": logging.getLogger().getEffectiveLevel(),
            "max_tokens": QUERY_MAX_TOKENS,
        }
        try:
            proc = await _spawn(_QUERY_WORKER, start)
        except OSError as e:
            self._start = None
            raise QueryEmbedUnavailable(f"the query worker could not start: {e!r}")
        self.proc, ok = proc, False
        try:
            async with asyncio.timeout(QUERY_START_SECONDS):
                frame = await self._frame(proc)
            if frame != {"phase": "ready"}:
                failure = (frame or {}).get("failure")
                if failure != MODEL_NOT_LOADED:
                    failure = f"no ready: {_shape(frame)}"
                raise QueryEmbedUnavailable(f"the query worker gave {failure}")
            ok = True
            return proc
        except TimeoutError:
            raise QueryEmbedUnavailable("the query worker passed its start bound")
        finally:
            if not ok:
                self._start = None
                await self._reap(proc)

    async def _exchange(self, text: str, deadline: float) -> List[float]:
        try:
            async with asyncio.timeout_at(deadline):
                await self._lock.acquire()
        except TimeoutError:
            raise QueryEmbedTimeout("waited for another query") from None
        try:
            if self.loop.time() < self._respawn_at:
                raise QueryEmbedTimeout("the query worker is in its backoff")
            try:
                async with asyncio.timeout_at(deadline):
                    proc = await asyncio.shield(self.started())
            except TimeoutError:
                raise QueryEmbedTimeout("the query worker is loading") from None
            return await self._ask(proc, text, deadline)
        finally:
            self._lock.release()

    async def _ask(self, proc: Any, text: str, deadline: float) -> List[float]:
        n, done = next(self._ids), False
        request = {"id": n, "q": text[:QUERY_SENT_MAX_CHARS]}
        self._received = 0
        try:
            async with asyncio.timeout_at(deadline):
                proc.stdin.write(json.dumps(request).encode() + b"\n")
                await proc.stdin.drain()
                frame = await self._frame(proc)
            if isinstance(frame, dict) and frame.get("id") == n and "failure" in frame:
                done = True  # the worker stands: an answer, not an end
            vector = _vector(frame, n)
            done = True
        except TimeoutError:
            self._back_off()  # its respawn is due after the reap below
            raise QueryEmbedTimeout("the query worker passed the deadline") from None
        except (BrokenPipeError, ConnectionResetError):
            raise QueryEmbedUnavailable("the query worker exited") from None
        finally:
            if not done:
                await self._reap(proc)
        self.backoff = 0.0
        if frame.get("truncated"):
            logger.info(
                "A query of %d characters, %s tokens, was embedded on its first %d",
                len(text),
                frame.get("tokens"),
                self.max_tokens,
            )
        return vector

    async def _frame(self, proc: Any) -> Optional[dict]:
        """The next frame but a log record (emitted here), or None at an end."""
        while True:
            try:
                line = await proc.stdout.readline()
            except ValueError:  # one line past the stream's limit
                raise QueryEmbedUnavailable("the answer passed its limit") from None
            if not line.endswith(b"\n"):
                return None
            self._received += len(line)
            if self._received > QUERY_OUTPUT_LIMIT_BYTES:
                raise QueryEmbedUnavailable("the answer passed its limit")
            try:
                frame = json.loads(line)
                if isinstance(frame, dict) and "log" in frame:
                    name, level, message, *frames = frame["log"]
                    extra = {"frames": frames[0]} if frames and frames[0] else None
                    logging.getLogger(name).log(level, message, extra=extra)
                    continue
            except (ValueError, TypeError) as e:
                raise QueryEmbedUnavailable("a malformed frame") from e
            return frame

    def _back_off(self) -> None:
        delay = self.backoff * 2 if self.backoff else QUERY_BACKOFF_FIRST_SECONDS
        self.backoff = min(delay, QUERY_BACKOFF_MAX_SECONDS)
        self._respawn_at = self.loop.time() + self.backoff
        self._respawn = self.loop.call_later(self.backoff, self.started)

    async def _reap(self, proc: Any) -> None:
        """Kill the worker and wait until it is reaped, a cancellation
        meanwhile included."""
        if self.proc is proc:
            self.proc, self._start = None, None
        if proc.returncode is None:
            proc.kill()
        reaping = asyncio.ensure_future(proc.communicate())
        cancelled = None
        while not reaping.done():
            try:
                await asyncio.shield(reaping)
            except asyncio.CancelledError as e:
                cancelled = e
        reaping.exception()
        if cancelled is not None:
            raise cancelled

    async def stop(self) -> None:
        """Cancel what runs and reap the worker."""
        if self._respawn is not None:
            self._respawn.cancel()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.proc is not None:
            await self._reap(self.proc)

    def kill_now(self) -> None:
        """Synchronously: kill the worker and reap it if it has ended."""
        if self._respawn is not None:
            self._respawn.cancel()
        proc, self.proc = self.proc, None
        if proc is not None and proc.returncode is None:
            try:
                os.kill(proc.pid, signal.SIGKILL)
                os.waitpid(proc.pid, os.WNOHANG)
            except (ProcessLookupError, ChildProcessError):
                pass


def _shape(frame: Any) -> str:
    return type(frame).__name__ if not isinstance(frame, dict) else str(sorted(frame))


def _vector(frame: Optional[dict], n: int) -> List[float]:
    """The answer to exchange ``n`` as 1024 finite floats; any other end or
    shape is unavailable."""
    import numpy as np

    if frame is None:
        raise QueryEmbedUnavailable("the query worker exited")
    if not isinstance(frame, dict) or frame.get("id") != n:
        raise QueryEmbedUnavailable(f"an answer to another query: {_shape(frame)}")
    if "failure" in frame:
        raise QueryEmbedUnavailable(f"the query failed: {frame['failure']}")
    try:
        raw = base64.b64decode(frame["v"], validate=True)
    except (KeyError, TypeError, ValueError):
        raw = b""
    if len(raw) != index_slot._DIMENSIONS * 4:
        raise QueryEmbedUnavailable(f"a vector of {len(raw)} bytes")
    values = np.frombuffer(raw, dtype="<f4")
    if not np.isfinite(values).all():
        raise QueryEmbedUnavailable("a vector with a non-finite value")
    return values.tolist()


_current: Optional[QueryWorker] = None


def _worker() -> QueryWorker:
    """This loop's ``QueryWorker``; a previous loop's worker is killed first."""
    global _current
    loop = asyncio.get_running_loop()
    if _current is None or _current.loop is not loop:
        if _current is not None:
            _current.kill_now()
        _current = QueryWorker(loop)
    return _current


async def embed(text: str, timeout: float) -> List[float]:
    """``text``'s BGE-M3 vector, at most ``QUERY_MAX_TOKENS`` of it, within
    ``timeout`` seconds. Raises ``QueryEmbedTimeout`` or
    ``QueryEmbedUnavailable``."""
    return await _worker().embed(text, timeout)


async def start() -> float:
    """Start this loop's worker and wait for ``ready`` (the startup preload),
    within ``QUERY_START_SECONDS``: the seconds it took."""
    began = time.monotonic()
    await asyncio.shield(_worker().started())
    return time.monotonic() - began


async def stop() -> None:
    """Stop this loop's worker, if it has one."""
    global _current
    worker, _current = _current, None
    if worker is not None and worker.loop is asyncio.get_running_loop():
        await worker.stop()
    elif worker is not None:
        worker.kill_now()
