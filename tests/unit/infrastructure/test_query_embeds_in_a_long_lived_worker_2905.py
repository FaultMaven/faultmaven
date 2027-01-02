"""Every query embed runs in the serving process's one long-lived query worker,
which its deadline kills and reaps before the next exchange (#2905).

The worker is ``query_worker_stub``: the real ``query_worker`` loop over a
stand-in model, a real process through the real ``query_embedder``. No stub
loads a model, and every stub ends by its own state or a kill, never by a
clock. The real model's check is ``test_model_workers_on_the_real_model``.
"""

import asyncio
import contextlib
import logging
import os
import signal
import sys
import threading
from types import SimpleNamespace

import numpy as np
import pytest

from faultmaven.bootstrap import lifespan
from faultmaven.infrastructure import embedding_guard, query_embedder, query_worker
from faultmaven.infrastructure import model_cache as model_cache_module
from faultmaven.infrastructure.embedding_guard import embed_query_or_raise
from faultmaven.infrastructure.encode_worker import MODEL_NOT_LOADED
from faultmaven.infrastructure.model_cache import BGE_M3_MODEL_ID, model_cache
from faultmaven.infrastructure.query_embedder import (
    QueryEmbedTimeout,
    QueryEmbedUnavailable,
)
from faultmaven.models.exceptions import KnowledgeBaseError
from tests.unit.infrastructure import query_worker_stub
from tests.unit.infrastructure.query_worker_stub import echo

pytestmark = [pytest.mark.unit]

_STUB = query_worker_stub.__name__


@pytest.fixture
def torch_build(monkeypatch, tmp_path):
    """Give the worker a torch of the test's own, whatever is installed: its
    ``version.py`` and ``__init__.py`` as text. The CPU build until called."""
    package = tmp_path / "path" / "torch"
    package.mkdir(parents=True)
    path = [str(package.parent), os.environ.get("PYTHONPATH", "")]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, path)))

    def write(version: str, init: str = "") -> None:
        (package / "version.py").write_text(version)
        (package / "__init__.py").write_text(init)

    write("cuda = None")
    return write


@pytest.fixture
async def stub(monkeypatch, tmp_path, caplog, torch_build):
    """Serve the stub as the query worker, its load named by the returned
    setter, on a CPU torch; the backoff starts at 50 ms, and a query is sent with
    0.1 s of its deadline left. The worker is stopped after."""
    caplog.set_level(logging.WARNING, logger=_STUB)
    caplog.set_level(logging.WARNING, logger=query_embedder.__name__)
    monkeypatch.setattr(query_embedder, "_QUERY_WORKER", _STUB)
    monkeypatch.setattr(query_embedder, "QUERY_BACKOFF_FIRST_SECONDS", 0.05)
    monkeypatch.setattr(query_embedder, "QUERY_SEND_MIN_SECONDS", 0.1)
    monkeypatch.setenv("FM_QUERY_GATE", str(tmp_path / "gate"))
    monkeypatch.setenv("FM_QUERY_STUB", "echo")
    yield lambda mode: monkeypatch.setenv("FM_QUERY_STUB", mode)
    await query_embedder.stop()


def _open_gate() -> None:
    with open(os.environ["FM_QUERY_GATE"], "w"):
        pass


async def _until(predicate) -> None:
    while not predicate():
        await asyncio.sleep(0.01)


def _worker() -> query_embedder.QueryWorker:
    return query_embedder._current


async def _entered(caplog) -> None:
    def seen():
        return any(
            r.getMessage().startswith(query_worker_stub.ENTERED) for r in caplog.records
        )

    await asyncio.wait_for(_until(seen), 30)


async def _reaped(proc) -> None:
    await asyncio.wait_for(_until(lambda: proc.returncode is not None), 30)


class _Blocking:
    """A model in this process's own cache: an encode run in this process
    blocks in it, so a thread inside it stays visible."""

    def __init__(self) -> None:
        self.release, self.calls = threading.Event(), 0

    def encode(self, *_args, **_kwargs):
        self.calls += 1
        self.release.wait(30)
        return np.zeros(1024, dtype="<f4")


#: The model's frames: the cache, sentence-transformers, the workers' jobs.
_MODEL_FILES = {model_cache_module.__file__, query_worker.__file__}
_MODEL_FILES.add(query_worker_stub.__file__)


def _threads_inside_a_model() -> list:
    return [
        thread_id
        for thread_id, frame in sys._current_frames().items()
        if any(
            f.f_code.co_filename in _MODEL_FILES
            or "sentence_transformers" in f.f_code.co_filename
            or f.f_code is _Blocking.encode.__code__
            for f in _stack(frame)
        )
    ]


async def _watched(monkeypatch, query) -> tuple:
    """Run ``query()`` with ``_Blocking`` in this process's model cache,
    watching for a thread of this process inside a model meanwhile: the
    query's task (done, or blocked in-process) and what was seen."""
    model = _Blocking()
    monkeypatch.setitem(model_cache._models, BGE_M3_MODEL_ID, model)
    task, inside = asyncio.ensure_future(query()), []
    while not task.done() and not inside:
        inside = _threads_inside_a_model()
        await asyncio.sleep(0.01)
    model.release.set()
    with contextlib.suppress(Exception):
        await task
    return task, inside, model


def _stack(frame):
    while frame is not None:
        yield frame
        frame = frame.f_back


async def _query(text: str, timeout: float = 30.0) -> list:
    return await query_embedder.embed(text, timeout)


# ---------------------------------------------------------------------------
# Pin (b): the deadline kills the worker; after the backoff the next answers
# ---------------------------------------------------------------------------


async def test_a_query_past_its_deadline_is_killed_and_the_next_answers(
    stub, monkeypatch
):
    await query_embedder.start()
    hung = _worker().proc
    monkeypatch.setattr(embedding_guard, "EMBED_TIMEOUT_SECONDS", 1.0)

    task, inside, model = await _watched(
        monkeypatch,
        lambda: embed_query_or_raise("hang on", subject="S", operation="t"),
    )
    assert (inside, model.calls) == ([], 0), "a thread here ran the query"
    await _reaped(hung)

    assert task.exception().error_code == "KNOWLEDGE_EMBEDDER_TIMEOUT"
    assert hung.returncode == -signal.SIGKILL
    await asyncio.wait_for(_until(lambda: _worker().proc is not None), 30)
    monkeypatch.setattr(embedding_guard, "EMBED_TIMEOUT_SECONDS", 30.0)
    answer = await embed_query_or_raise("after", subject="S", operation="t")
    assert answer == echo("after")
    assert _worker().proc is not hung


async def test_the_backoff_doubles_and_a_good_answer_resets_it(stub):
    seen = []
    for _ in range(2):
        await query_embedder.start()
        with pytest.raises(QueryEmbedTimeout):
            await _query("hang", 1.0)
        seen.append(_worker().backoff)
        await asyncio.wait_for(_until(lambda: _worker().proc is not None), 30)
    assert await _query("fine") == echo("fine")
    assert seen + [_worker().backoff] == [0.05, 0.1, 0.0]


async def test_a_query_in_the_backoff_refuses_and_spawns_nothing(
    stub, monkeypatch, caplog
):
    await query_embedder.start()
    monkeypatch.setattr(query_embedder, "QUERY_BACKOFF_FIRST_SECONDS", 3600.0)
    with pytest.raises(QueryEmbedTimeout):
        await _query("hang", 1.0)
    await asyncio.wait_for(_until(lambda: _worker().proc is None), 30)

    with pytest.raises(QueryEmbedTimeout, match="backoff"):
        await _query("refused")
    assert _worker().proc is None and _worker()._start is None
    assert "The query worker is restarting: a query refused" in caplog.messages


async def test_a_start_that_fails_twice_backs_off_twice(stub, monkeypatch):
    """A load failure backs off as a deadline kill does: the respawn after
    the first fails too, and the backoff doubles; a query meanwhile refuses
    and spawns nothing."""
    stub("load_fails")
    spawned = []
    real = query_embedder._spawn

    async def record(module, start):
        spawned.append(await real(module, start))
        return spawned[-1]

    monkeypatch.setattr(query_embedder, "_spawn", record)
    with pytest.raises(QueryEmbedUnavailable, match="BGE-M3 would not load"):
        await query_embedder.start()
    first = _worker().backoff
    await asyncio.wait_for(_until(lambda: _worker().backoff == 0.1), 30)
    monkeypatch.setattr(query_embedder, "QUERY_BACKOFF_MAX_SECONDS", 3600.0)
    monkeypatch.setattr(query_embedder.QueryWorker, "started", lambda self: None)
    _worker()._respawn_at = _worker().loop.time() + 3600

    with pytest.raises(QueryEmbedTimeout, match="backoff"):
        await _query("refused")
    assert (first, len(spawned)) == (0.05, 2)
    assert all(p.returncode is not None for p in spawned)


# ---------------------------------------------------------------------------
# One exchange at a time; no caller reads another's answer
# ---------------------------------------------------------------------------


async def test_a_cancelled_caller_leaves_the_next_query_its_own_answer(stub, caplog):
    await query_embedder.start()
    first = asyncio.create_task(_query("gate: first"))
    await _entered(caplog)
    first.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await first
    second = asyncio.create_task(_query("second"))
    await asyncio.sleep(0)
    _open_gate()

    assert await second == echo("second")
    assert first.cancelled()


async def test_two_queries_both_answer_and_a_third_past_its_deadline_kills_nothing(
    stub, caplog
):
    await query_embedder.start()
    proc = _worker().proc
    first = asyncio.create_task(_query("gate: a"))
    await _entered(caplog)
    second = asyncio.create_task(_query("b"))

    with pytest.raises(QueryEmbedTimeout, match="another query"):
        await _query("c", 0.2)
    _open_gate()

    assert (await first, await second) == (echo("gate: a"), echo("b"))
    assert _worker().proc is proc and proc.returncode is None


# ---------------------------------------------------------------------------
# The start
# ---------------------------------------------------------------------------


async def test_a_slow_load_outlives_the_first_refusal_and_answers_the_second(stub):
    stub("gated_load")
    with pytest.raises(QueryEmbedTimeout, match="loading"):
        await _query("first", 0.5)
    loading = _worker().proc
    assert loading is not None and loading.returncode is None
    _open_gate()

    assert await _query("second") == echo("second")
    assert _worker().proc is loading


def _torch_records(caplog) -> list:
    """Where the worker's own records stand in the parent's log."""
    named = [r.name == query_worker.__name__ for r in caplog.records]
    return [i for i, own in enumerate(named) if own]


@pytest.mark.parametrize(
    "version,warned",
    [("cuda = '13.0'", 1), ("cuda = None", 0), ("", 0), ("raise RuntimeError", 0)],
    ids=["cuda", "cpu", "no_cuda_name", "version_raises"],
)
async def test_any_torch_loads_and_only_a_cuda_one_is_warned_of(
    stub, torch_build, caplog, version, warned
):
    """A CUDA build works at some thread counts (#3545): never refused."""
    torch_build(version)
    assert await _query("any") == echo("any")
    assert len(_torch_records(caplog)) == warned


async def test_a_cuda_torch_is_named_before_its_load_aborts(stub, torch_build, caplog):
    """The abort itself logs nothing, so the record goes out before the load.
    It names a command that replaces the build: over an installed torch, pip
    skips a plain install (#3545)."""
    torch_build("cuda = '13.0'")
    stub("aborts")
    with pytest.raises(QueryEmbedUnavailable, match="no ready"):
        await query_embedder.start()

    (named,) = _torch_records(caplog)
    refusals = [i for i, m in enumerate(caplog.messages) if "gave no ready" in m]
    assert caplog.records[named].levelname == "WARNING" and named < refusals[0]
    assert "CUDA build" in caplog.messages[named]
    assert (
        "pip install --force-reinstall --no-deps torch "
        "--index-url https://download.pytorch.org/whl/cpu"
    ) in caplog.messages[named]


async def test_a_torch_whose_import_fails_is_logged_with_its_own_error(
    stub, torch_build, caplog
):
    """As the real one can, this torch raises another error at a second import:
    the check must not be the first."""
    caplog.set_level(logging.WARNING, logger=model_cache_module.__name__)
    torch_build(
        "cuda = '13.0'",
        init="import sys\n"
        "again = hasattr(sys, 'torch_tried')\n"
        "sys.torch_tried = True\n"
        "raise RuntimeError if again else ValueError\n",
    )
    stub("imports_torch")
    with pytest.raises(QueryEmbedUnavailable, match=MODEL_NOT_LOADED):
        await query_embedder.start()
    (failed,) = [m for m in caplog.messages if "Failed to load BGE-M3" in m]
    assert "ValueError" in failed


async def test_a_worker_that_never_sends_ready_is_killed_at_the_start_bound(
    stub, monkeypatch
):
    stub("never_ready")
    monkeypatch.setattr(query_embedder, "QUERY_START_SECONDS", 1.0)
    monkeypatch.setattr(query_embedder, "QUERY_BACKOFF_FIRST_SECONDS", 3600.0)
    spawned = []
    real = query_embedder._spawn

    async def record(module, start):
        spawned.append(await real(module, start))
        return spawned[-1]

    monkeypatch.setattr(query_embedder, "_spawn", record)
    with pytest.raises(QueryEmbedUnavailable, match="start bound"):
        await query_embedder.start()
    assert spawned[0].returncode == -signal.SIGKILL
    assert _worker().proc is None


# ---------------------------------------------------------------------------
# Every other end is unavailable, and the worker is reaped
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "load,query",
    [
        ("load_fails", "any"),
        ("bad_start", "any"),
        ("echo", "exit"),
        ("echo", "malformed"),
        ("echo", "mismatch"),
        ("echo", "huge"),
        ("echo", "nan"),
    ],
)
async def test_every_other_end_is_unavailable_and_reaps_the_worker(
    stub, monkeypatch, caplog, load, query
):
    """Each end refuses unavailable, logs its reason and the reaped worker's
    exit code, and backs off; the respawn after it answers."""
    stub(load)
    spawned = []
    real = query_embedder._spawn

    async def record(module, start):
        spawned.append(await real(module, start))
        return spawned[-1]

    monkeypatch.setattr(query_embedder, "_spawn", record)
    with pytest.raises(KnowledgeBaseError) as refused:
        await embed_query_or_raise(query, subject="S", operation="t")

    assert refused.value.error_code == "KNOWLEDGE_EMBEDDER_UNAVAILABLE"
    assert spawned[0].returncode is not None
    assert _worker().proc is None and _worker().backoff == 0.05
    reasons = [m for m in caplog.messages if m.startswith("Query embed unavailable")]
    assert len(reasons) == 1, caplog.messages
    reaped = f"Query worker {spawned[0].pid} reaped (exit {spawned[0].returncode})"
    assert reaped in caplog.messages
    stub("echo")
    await asyncio.wait_for(_until(lambda: _worker()._start is not None), 30)
    assert await _query("next") == echo("next")
    assert len(spawned) == 2


async def test_a_query_that_raises_is_unavailable_and_the_worker_stands(stub):
    await query_embedder.start()
    proc = _worker().proc
    with pytest.raises(QueryEmbedUnavailable, match="RuntimeError"):
        await _query("raises")
    assert await _query("next") == echo("next")
    assert _worker().proc is proc


async def test_each_exchange_forwards_up_to_the_record_cap(stub, caplog):
    """The worker's cap on forwarded log records holds per exchange: each
    chatty query logs 61 records (its entry and 60 more), forwards 50 and
    counts the other 11."""
    caplog.set_level(logging.WARNING)
    for text in ("chatty one", "chatty two"):
        assert await _query(text) == echo(text)
    stub_records = [r for r in caplog.records if r.name == _STUB]
    dropped = [m for m in caplog.messages if m.endswith("were not forwarded")]
    assert len(stub_records) == 100
    assert dropped == ["11 more log records were not forwarded"] * 2


async def test_a_stopped_worker_spawns_nothing_after_its_backoff(stub, monkeypatch):
    """``stop()`` reaps the worker with no respawn behind it: no backoff is
    pending, and the loop run past the backoff (50 ms) spawns nothing."""
    spawned = []
    real = query_embedder._spawn

    async def record(module, start):
        spawned.append(module)
        return await real(module, start)

    monkeypatch.setattr(query_embedder, "_spawn", record)
    await query_embedder.start()
    worker = _worker()
    await query_embedder.stop()
    pending = worker._respawn is not None and not worker._respawn.cancelled()
    await asyncio.sleep(10 * query_embedder.QUERY_BACKOFF_FIRST_SECONDS)

    assert (pending, len(spawned), worker.proc) == (False, 1, None)


async def test_a_start_after_an_exchange_past_its_output_limit_is_not_refused(
    stub, caplog
):
    """A loud query's log records pass the output limit within its exchange;
    the respawned worker's start counts its own bytes, not those."""
    with pytest.raises(QueryEmbedUnavailable, match="output limit"):
        await _query("loud")
    await asyncio.wait_for(_until(lambda: _worker()._start is not None), 30)

    assert await _query("next") == echo("next")


async def test_the_worker_resets_its_record_cap_before_ready(stub, caplog):
    """A load that logs 60 records forwards 50 and counts the other 10 before
    ``ready``, so the first query's own record is forwarded."""
    caplog.set_level(logging.WARNING)
    stub("chatty_load")
    await query_embedder.start()
    assert await _query("first") == echo("first")

    assert "10 more log records were not forwarded" in caplog.messages
    assert [m for m in caplog.messages if m.startswith(query_worker_stub.ENTERED)]


async def test_a_query_with_too_little_deadline_left_is_not_sent(
    stub, monkeypatch, caplog
):
    await query_embedder.start()
    proc = _worker().proc
    monkeypatch.setattr(query_embedder, "QUERY_SEND_MIN_SECONDS", 5.0)

    with pytest.raises(QueryEmbedTimeout, match="too little"):
        await _query("never sent", 1.0)

    floor = [m for m in caplog.messages if "under the 5.00 s send floor" in m]
    assert len(floor) == 1, caplog.messages
    assert _worker().proc is proc and proc.returncode is None
    assert not [m for m in caplog.messages if m.startswith(query_worker_stub.ENTERED)]
    assert await _query("next") == echo("next")


async def test_time_just_under_the_send_floor_reads_under_it(monkeypatch, caplog):
    """The floor's warning truncates the time left, so 4.9999 s against a
    5 s floor never reads as 5."""
    caplog.set_level(logging.WARNING, logger=query_embedder.__name__)
    monkeypatch.setattr(query_embedder, "QUERY_SEND_MIN_SECONDS", 5.0)
    worker = query_embedder.QueryWorker(asyncio.get_running_loop())

    with pytest.raises(QueryEmbedTimeout, match="too little"):
        await worker._ask(None, "q", worker.loop.time() + 4.9999)

    (message,) = [m for m in caplog.messages if "send floor" in m]
    left = float(message.split("A query with ")[1].split(" s ")[0])
    assert left < 5.0 and "under the 5.00 s send floor" in message, message


async def test_a_query_that_waited_for_the_lock_refuses_and_kills_nothing(
    stub, monkeypatch, caplog
):
    """With 3 s of a deadline and a 5 s send floor, a query that waits for
    the lock refuses unsent when it takes it: the worker it would have
    overrun is not killed."""
    await query_embedder.start()
    proc = _worker().proc
    monkeypatch.setattr(query_embedder, "QUERY_SEND_MIN_SECONDS", 5.0)
    first = asyncio.create_task(_query("gate: a"))
    await _entered(caplog)
    second = asyncio.create_task(_query("b", 3.0))
    await asyncio.sleep(0)
    _open_gate()

    assert await first == echo("gate: a")
    with pytest.raises(QueryEmbedTimeout, match="too little"):
        await second
    assert _worker().proc is proc and proc.returncode is None
    assert await _query("c") == echo("c")


async def test_a_long_query_is_cut_and_its_truncation_logged(stub, caplog):
    """The worker gets at most ``QUERY_SENT_MAX_CHARS`` of a query, and the
    stub counts a token a word: the log states the lengths, never the text."""
    caplog.set_level(logging.INFO, logger=query_embedder.__name__)
    long = "word " * 3000
    sent = long[: query_embedder.QUERY_SENT_MAX_CHARS]

    assert await _query(long) == echo(sent)
    (record,) = [r for r in caplog.records if "embedded on its first" in r.getMessage()]
    assert record.getMessage() == (
        f"A query of {len(long)} characters, {len(sent.split()) + 2} tokens, "
        f"was embedded on its first {embedding_guard.QUERY_MAX_TOKENS}"
    )
    assert await _query("short query") == echo("short query")
    assert (
        len([r for r in caplog.records if "embedded on its first" in r.getMessage()])
        == 1
    )


# ---------------------------------------------------------------------------
# The loop, the lifespan and the serving process
# ---------------------------------------------------------------------------


def test_a_loop_change_kills_the_previous_worker(monkeypatch):
    """A second loop's first query kills the first loop's worker before it
    makes its own: the first worker's pid is gone."""
    monkeypatch.setattr(query_embedder, "_QUERY_WORKER", _STUB)
    monkeypatch.setenv("FM_QUERY_STUB", "echo")
    first, second = asyncio.new_event_loop(), asyncio.new_event_loop()
    try:
        first.run_until_complete(query_embedder.start())
        old = _worker().proc
        assert second.run_until_complete(_query("new")) == echo("new")
        first.run_until_complete(old.communicate())
        second.run_until_complete(query_embedder.stop())
    finally:
        first.close()
        second.close()

    assert old.returncode == -signal.SIGKILL
    with pytest.raises(ProcessLookupError):
        os.kill(old.pid, 0)


def test_a_killed_worker_is_collected_by_its_own_loop(monkeypatch):
    """The process has ended before ``kill_now`` returns, and its loop's wait for
    it is held until then: the loop, still running, reads the kill's exit status
    (#3740). The hold has a bound, so a worker that fails to start ends the test."""
    monkeypatch.setattr(query_embedder, "_QUERY_WORKER", _STUB)
    monkeypatch.setenv("FM_QUERY_STUB", "echo")
    real_wait, real_kill, release = os.waitpid, os.kill, threading.Event()

    def held_wait(pid, options):
        if options == 0:  # the loop's blocking wait
            release.wait(30)
        return real_wait(pid, options)

    def kill_and_see_it_end(pid, sig):
        real_kill(pid, sig)
        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)  # leaves it uncollected

    monkeypatch.setattr(os, "waitpid", held_wait)
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(query_embedder.start())
        proc = _worker().proc
        monkeypatch.setattr(os, "kill", kill_and_see_it_end)
        _worker().kill_now()
        release.set()
        loop.run_until_complete(proc.communicate())
    finally:
        release.set()
        loop.close()

    assert proc.returncode == -signal.SIGKILL
    with pytest.raises(ProcessLookupError):
        real_kill(proc.pid, 0)


async def test_the_lifespan_preload_awaits_ready_and_the_stop_reaps(stub):
    settings = SimpleNamespace(
        embedding=SimpleNamespace(
            lazy_load_ml_models=True, preload_models=["BAAI/bge-m3"]
        )
    )
    await lifespan._preload_models(settings)
    proc = _worker().proc
    assert proc is not None and _worker()._start.done()
    assert model_cache.peek_bge_m3_model() is None

    stops = dict(lifespan._serving_stops(SimpleNamespace(state=SimpleNamespace())))
    await stops["Stopping the query worker"]()
    assert proc.returncode == -signal.SIGKILL
    assert query_embedder._current is None


async def test_a_preload_that_fails_leaves_startup_running(stub, caplog):
    caplog.set_level(logging.WARNING, logger=lifespan.__name__)
    stub("load_fails")
    settings = SimpleNamespace(
        embedding=SimpleNamespace(lazy_load_ml_models=False, preload_models=[])
    )
    await lifespan._preload_models(settings)

    assert any(
        "Failed to pre-load BAAI/bge-m3: QueryEmbedUnavailable" in r.getMessage()
        for r in caplog.records
    )
    assert _worker().proc is None


async def test_no_thread_of_this_process_embeds(stub, monkeypatch):
    """The serving process hands no query to a thread: with a model in its
    own cache that blocks any encode run here, the query answers from the
    worker, and no thread of this process was ever inside a model."""
    before = {t.ident for t in threading.enumerate()}
    task, inside, model = await _watched(monkeypatch, lambda: _query("one"))

    assert (inside, model.calls) == ([], 0), "a thread here ran the query"
    assert task.result() == echo("one")
    new = {t.name for t in threading.enumerate() if t.ident not in before}
    assert all(not name.startswith("asyncio_") for name in new), new
