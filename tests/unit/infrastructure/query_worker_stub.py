"""A query worker for #2905's tests, served in place of ``query_worker``
(``query_embedder._QUERY_WORKER``).

It runs the REAL ``query_worker.main`` over a stand-in model: the load is
picked by ``FM_QUERY_STUB`` (``echo``, ``load_fails``, ``never_ready``,
``gated_load``, ``chatty_load``, ``bad_start``, and, naming the torch installed,
``cuda_torch``, ``no_torch``), each query's behaviour by its
first word (``hang``, ``gate:``, ``exit``, ``chatty``, ``loud``, ``raises``,
``nan``, and, in the answer, ``malformed``, ``mismatch``, ``huge``); any other
query is echoed: its vector holds the code points of its first 1,024
characters. A gate is the file ``FM_QUERY_GATE``. Every stub ends by its own
state, never by a clock.
"""

import logging
import os
import sys
import time
from types import SimpleNamespace

from faultmaven.infrastructure import model_cache, query_worker

logger = logging.getLogger(__spec__.name)

#: The record the stub logs once it holds a query, with its pid.
ENTERED = "the query stub has the query"

#: The record the stub logs once its model loads in a mode naming a torch.
LOADED = "the query stub loaded its model"


def echo(text: str) -> list:
    """The vector the stub answers ``text`` with."""
    codes = [float(ord(c)) for c in text[:1024]]
    return codes + [0.0] * (1024 - len(codes))


def _gate() -> None:
    while not os.path.exists(os.environ["FM_QUERY_GATE"]):
        time.sleep(0.01)


class StandIn:
    def __init__(self, _name):
        mode = os.environ.get("FM_QUERY_STUB", "echo")
        if mode == "never_ready":
            time.sleep(3600)
        if mode == "gated_load":
            _gate()
        if mode.endswith("_torch"):
            logger.warning(LOADED)
        if mode == "chatty_load":
            for i in range(60):
                logger.warning("load chatter %d", i)

    def tokenizer(self, text, **_kwargs):
        return {"input_ids": [0] * (len(text.split()) + 2)}

    def encode(self, text):
        import numpy as np

        logger.warning("%s %d", ENTERED, os.getpid())
        if text.startswith("hang"):
            time.sleep(3600)
        if text.startswith("gate:"):
            _gate()
        if text.startswith("exit"):
            os._exit(1)
        if text.startswith("chatty"):
            for i in range(60):
                logger.warning("chatter %d", i)
        if text.startswith("loud"):
            for i in range(50):
                logger.warning("loud %d %s", i, "x" * 1900)
        if text.startswith("raises"):
            raise RuntimeError("an encode that failed")
        vector = np.array(echo(text), dtype="<f4")
        if text.startswith("nan"):
            vector[0] = np.nan
        return vector


def _load(threads):
    mode = os.environ.get("FM_QUERY_STUB")
    version = SimpleNamespace(cuda="13.0" if mode == "cuda_torch" else None)
    torch = None if mode == "no_torch" else SimpleNamespace(version=version)
    sys.modules["torch"] = torch  # None: its import raises ImportError
    model_cache.configure_inference_threads = lambda: threads  # no torch
    model_cache.SENTENCE_TRANSFORMERS_AVAILABLE = mode != "load_fails"
    model_cache.SentenceTransformer = StandIn
    return query_worker._load(threads)


def _answer(model, request, max_tokens):
    frame = query_worker._answer(model, request, max_tokens)
    if request["q"].startswith("malformed"):
        return ["not", "a", "frame"]
    if request["q"].startswith("mismatch"):
        frame["id"] += 1000
    if request["q"].startswith("huge"):
        frame["v"] = "A" * 100_000
    return frame


if __name__ == "__main__":
    if os.environ.get("FM_QUERY_STUB") == "bad_start":
        sys.stdout.write("[1]\n")  # a first frame that is no dict
        sys.exit(0)
    sys.exit(query_worker.main(load=_load, answer=_answer))
