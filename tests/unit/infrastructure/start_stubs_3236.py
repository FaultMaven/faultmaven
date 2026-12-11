"""A phased worker for the call-bound tests (#3236).

``FM_START_STUB`` (inherited from the test's environment) names how its start
and its work behave: ``slow`` sleeps ``FM_START_STUB_SECONDS`` before it
reports ready, as a start on a starved host is slow; ``hang`` never reports
ready and uses no CPU; ``spin`` never reports ready and uses all it gets;
``slow_work`` starts at once and sleeps ``FM_START_STUB_SECONDS`` in its work;
``slow_both`` sleeps that before ready and never ends its work.
``FM_START_STUB_PARENT`` is the test process's pid.
The start's behaviour runs before any import of the package (a hung or
spinning stub first dies with its parent and caps its CPU, as ``serve`` would),
so a hung start's CPU is the interpreter's alone.
"""

import os
import time

_MODE = os.environ.get("FM_START_STUB", "")
_SECONDS = float(os.environ.get("FM_START_STUB_SECONDS", "0"))


def _die_with_the_parent() -> None:
    """As ``serve`` would: killed with its parent, and capped in CPU, so a
    stub that never serves cannot outlive a test process that died."""
    import ctypes
    import resource
    import signal

    if ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL) != 0:
        raise SystemExit("PR_SET_PDEATHSIG was refused")  # PR_SET_PDEATHSIG
    if os.getppid() != int(os.environ["FM_START_STUB_PARENT"]):
        raise SystemExit("the test process died before the stub armed its signal")
    resource.setrlimit(resource.RLIMIT_CPU, (30, 31))


if __name__ == "__main__":
    if _MODE in ("hang", "spin"):
        _die_with_the_parent()
    if _MODE == "hang":
        while True:
            time.sleep(3600)
    if _MODE == "spin":
        while True:
            pass
    if _MODE in ("slow", "slow_both"):
        time.sleep(_SECONDS)

    import sys

    from faultmaven.infrastructure import worker_process

    def _job(request, send):
        def work():
            if _MODE == "slow_work":
                time.sleep(_SECONDS)
            while _MODE == "slow_both":
                time.sleep(3600)
            return "answered"

        return work

    sys.exit(worker_process.serve(_job, "start stub", result_parts=lambda a: [a]))
