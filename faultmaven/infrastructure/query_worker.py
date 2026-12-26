"""The serving process's one long-lived query worker, run as ``python -m`` by
``query_embedder`` (Principle 14, #2905).

Its start line carries the parent's pid, its memory limit, its threads, the
log level and ``max_tokens``. It pins the thread knobs before any import reads
them, bounds itself (``worker_process._bound``, no ``RLIMIT_CPU``: its
parent's deadlines kill it), loads BGE-M3 through ``ModelCache`` with
``max_seq_length = max_tokens``, and sends ``ready`` or a failure carrying
``encode_worker.MODEL_NOT_LOADED``. Then each request line ``{"id", "q"}``
gets one answer line: ``{"id", "v", "tokens", "truncated"}``, the vector as
little-endian float32, base64, or ``{"id", "failure"}``, the class's name.
Frames go to the original stdout only; fd 1 points at stderr. Each start and
exchange forwards up to ``worker_process.MAX_FORWARDED_RECORDS`` log records,
and a count of the rest before its answer.
"""

import base64
import json
import logging
import os
import sys
from typing import Any, Callable, Dict

from faultmaven.infrastructure import worker_process
from faultmaven.infrastructure.encode_worker import MODEL_NOT_LOADED, THREAD_KNOBS

#: Its importable name: run as ``python -m``, ``__name__`` is ``__main__``.
logger = logging.getLogger(__spec__.name)


def _torch_is_cuda() -> bool:
    try:
        from torch import version
    except (ImportError, OSError):
        return False  # the cache's load meets it too, and logs it
    return version.cuda is not None


def _load(threads: int) -> Any:
    """BGE-M3, or None, through the cache's load and its thread pin. None on a
    CUDA torch, logged: its load aborts the process at the memory limit."""
    from faultmaven.infrastructure import model_cache

    if _torch_is_cuda():
        # Forced: over an installed torch, a plain install changes nothing.
        logger.error(
            "The query worker cannot run on the installed torch, a CUDA build: "
            "its memory limit is measured for the CPU build. Searches that embed "
            "a query are unavailable until the CPU build replaces it: pip install "
            "--force-reinstall --no-deps torch "
            "--index-url https://download.pytorch.org/whl/cpu"
        )
        return None
    model_cache.THREAD_COUNT = threads
    return model_cache.ModelCache().get_bge_m3_model("query-worker")


def _answer(model: Any, request: Dict[str, Any], max_tokens: int) -> Dict[str, Any]:
    """One query's answer: its vector, and its token count, special tokens
    included, against ``max_tokens``."""
    import numpy as np

    from faultmaven.infrastructure.model_cache import BGE_M3_MAX_SEQ_LENGTH

    cut = {"truncation": True, "max_length": BGE_M3_MAX_SEQ_LENGTH}
    tokens = len(model.tokenizer(request["q"], **cut)["input_ids"])
    raw = np.ascontiguousarray(model.encode(request["q"]), dtype="<f4").tobytes()
    vector = base64.b64encode(raw).decode("ascii")
    return {"id": request["id"], "v": vector, "tokens": tokens}


def _reset(forward: Any) -> None:
    """Each start and exchange forwards up to the cap: the records past it are
    counted, before its answer."""
    forward.report_dropped()
    forward._sent = 0


def main(
    load: Callable[[int], Any] = _load, answer: Callable[..., Dict] = _answer
) -> int:
    out = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)

    def send(frame: Any) -> None:
        out.write((json.dumps(frame) + "\n").encode("ascii"))
        out.flush()

    try:
        start = json.loads(sys.stdin.buffer.readline())
        for knob in THREAD_KNOBS:
            os.environ[knob] = str(int(start["threads"]))
        forward = worker_process._Forward(send)
        logging.getLogger().handlers[:] = [forward]
        logging.getLogger().setLevel(start["log_level"])
        worker_process._bound(start["parent_pid"], start["memory_bytes"], None)
        try:
            model = load(int(start["threads"]))
        except (KeyboardInterrupt, SystemExit, MemoryError):
            raise
        except BaseException:  # a pyo3 panic too (#2851)
            model = None
        if model is None:
            send({"failure": MODEL_NOT_LOADED})
            return 1
        max_tokens = int(start["max_tokens"])
        model.max_seq_length = max_tokens
        _reset(forward)
        send({"phase": "ready"})
        for line in sys.stdin.buffer:
            request = json.loads(line)
            try:
                frame = answer(model, request, max_tokens)
                if isinstance(frame, dict) and "tokens" in frame:
                    frame["truncated"] = frame["tokens"] > max_tokens
            except MemoryError:
                raise
            except Exception as e:
                frame = {"id": request["id"], "failure": type(e).__name__}
            _reset(forward)
            send(frame)
    except MemoryError:
        os._exit(worker_process.OUT_OF_MEMORY_EXIT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
