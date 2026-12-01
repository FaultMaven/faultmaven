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

import pytest

from faultmaven.bootstrap import lifespan
from faultmaven.infrastructure import embedding_guard, query_embedder, query_worker
from faultmaven.infrastructure.embedding_guard import embed_query_or_raise
from faultmaven.infrastructure.model_cache import model_cache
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
async def stub(monkeypatch, tmp_path, caplog):
    """Serve the stub as the query worker, its load named by the returned
    setter; the backoff starts at 50 ms. The worker is stopped after."""
    caplog.set_level(logging.WARNING, logger=_STUB)
    monkeypatch.setattr(query_embedder, "_QUERY_WORKER", _STUB)
    monkeypatch.setattr(query_embedder, "QUERY_BACKOFF_FIRST_SECONDS", 0.05)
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


def _threads_inside_a_query() -> list:
    files = {query_worker.__file__, query_worker_stub.__file__}
    return [
        thread_id
        for thread_id, frame in sys._current_frames().items()
        if any(f.f_code.co_filename in files for f in _stack(frame))
    ]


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

    with pytest.raises(KnowledgeBaseError) as refused:
        await embed_query_or_raise("hang on", subject="S", operation="t")
    await _reaped(hung)

    assert refused.value.error_code == "KNOWLEDGE_EMBEDDER_TIMEOUT"
    assert hung.returncode == -signal.SIGKILL
    assert _threads_inside_a_query() == []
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


async def test_a_query_in_the_backoff_refuses_and_spawns_nothing(stub, monkeypatch):
    await query_embedder.start()
    monkeypatch.setattr(query_embedder, "QUERY_BACKOFF_FIRST_SECONDS", 3600.0)
    with pytest.raises(QueryEmbedTimeout):
        await _query("hang", 1.0)
    await asyncio.wait_for(_until(lambda: _worker().proc is None), 30)

    with pytest.raises(QueryEmbedTimeout, match="backoff"):
        await _query("refused")
    assert _worker().proc is None and _worker()._start is None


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


async def test_a_worker_that_never_sends_ready_is_killed_at_the_start_bound(
    stub, monkeypatch
):
    stub("never_ready")
    monkeypatch.setattr(query_embedder, "QUERY_START_SECONDS", 1.0)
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
        ("echo", "exit"),
        ("echo", "malformed"),
        ("echo", "mismatch"),
        ("echo", "huge"),
        ("echo", "nan"),
    ],
)
async def test_every_other_end_is_unavailable_and_reaps_the_worker(
    stub, monkeypatch, load, query
):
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
    assert _worker().proc is None
    stub("echo")
    assert await _query("next") == echo("next")
    assert len(spawned) == 2


async def test_a_query_that_raises_is_unavailable_and_the_worker_stands(stub):
    await query_embedder.start()
    proc = _worker().proc
    with pytest.raises(QueryEmbedUnavailable, match="RuntimeError"):
        await _query("raises")
    assert await _query("next") == echo("next")
    assert _worker().proc is proc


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


async def test_no_thread_of_this_process_embeds(stub):
    """The serving process never loads BGE-M3 and hands no query to a thread."""
    before = {t.ident for t in threading.enumerate()}
    assert await _query("one") == echo("one")
    assert model_cache.peek_bge_m3_model() is None
    assert _threads_inside_a_query() == []
    new = {t.name for t in threading.enumerate() if t.ident not in before}
    assert all(not name.startswith("asyncio_") for name in new), new
