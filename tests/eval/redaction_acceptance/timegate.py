"""The time gate (D8): median ≤ 0.5 ms/KB and p99 ≤ 2 ms/KB on stored pastes,
a 1 MB text under 2.0 s, and every cost row at most the p99 rate, on an
idle box, beside a control engine timed in the same run.

    python -m tests.eval.redaction_acceptance.timegate --engine secrets \\
        --local ~/.local/share/faultmaven-redactor-stageA/local

The stored tier is local only (D5), so the gate reads it from ``--local``.
ms/KB is per paste at its true size, so a fixed per-call cost on a short
paste counts against the engine. The 1 MB check runs every ``large.py`` text
of about 1 MB; the fixed tiers' cost rows (hostile inputs from review) are
each judged against the p99 rate.

How it is read (B4 consensus with Fable, owner delegated, round 4; the
control's 1 MB classes changed at B5, below; the result records both):

- Each paste is timed ``REPS`` (9) times, each cost row ``COST_REPS`` (25),
  each 1 MB text ``ONE_MB_REPS`` (3); the fastest run is kept: the gate
  measures the engine, not the scheduler.
- The control (``CONTROL_COMMIT``, stage B3 as merged) is timed beside the
  engine, interleaved per text with the order rotated. A run in which the
  control itself misses a threshold is void: not a pass, not a miss. A
  figure without its control cannot be read on a box whose speed moves by
  a fifth between runs.
- The control's 1 MB check covers the classes ``large.py`` held at its own
  commit, read from there (B5, Fable's ruling). B5 added classes the control
  was never judged on, and it misses two of them whatever the box's speed
  (2.0 to 3.6 s in each of eight runs), which made every run void. The
  engine is judged on every class.
- ``RUNS`` (2) consecutive runs must each pass; a miss in either is a miss,
  a void run beside it included. Fewer runs, or another control, is not a
  gate reading: the result says so and the exit is non-zero.
- The box must be idle: the gate refuses to judge when the one-minute load
  average is above a quarter of the cores (a development box may host a VM
  cluster that holds several cores for good; ``--force`` reports anyway,
  marked). It is tested before each run; a run that starts over it is void.
  Nothing else of the runner's runs during a gate run.
"""

from __future__ import annotations

import argparse
import ast
import importlib
import json
import os
import pathlib
import statistics
import subprocess
import sys
import tempfile
import time

from tests.eval.redaction_acceptance import floors, large, rowset
from tests.eval.redaction_acceptance.engines import Engine, load

IDLE_LOAD = (os.cpu_count() or 4) / 4
REPS = 9
COST_REPS = 25
ONE_MB_REPS = 3
RUNS = 2
#: The control: the secrets package at stage B3's merge.
CONTROL_COMMIT = "ef50ea42f"
_PACKAGE = "faultmaven/infrastructure/security/secrets"


_LARGE = "tests/eval/redaction_acceptance/large.py"


def classes_in(source: str) -> frozenset[str]:
    """The names of the 1 MB classes (``GENERATORS``) ``source``, a version of
    ``large.py``, holds."""
    for node in ast.parse(source).body:
        target = getattr(node, "target", None) or getattr(node, "targets", [None])[0]
        if isinstance(target, ast.Name) and target.id == "GENERATORS":
            return frozenset(k.value for k in node.value.keys)  # type: ignore
    raise ValueError("no GENERATORS in it")


def control_classes(commit: str = CONTROL_COMMIT) -> frozenset[str]:
    """The 1 MB classes the control was judged on."""
    return classes_in(
        subprocess.check_output(["git", "show", f"{commit}:{_LARGE}"], text=True)
    )


def control_engine(commit: str = CONTROL_COMMIT) -> Engine:
    """The secrets package at ``commit``, copied out of git under its own
    name (``secrets_control``) so it loads beside the one under test."""
    root = pathlib.Path(
        subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"], text=True
        ).strip()
    ).resolve()
    names = subprocess.check_output(
        ["git", "ls-tree", "--name-only", f"{commit}:{_PACKAGE}"], text=True, cwd=root
    ).split()
    home = pathlib.Path(tempfile.mkdtemp(prefix="timegate-control-"))
    (home / "secrets_control").mkdir()
    dotted = _PACKAGE.replace("/", ".")
    for name in names:
        if name.endswith(".py"):
            src = subprocess.check_output(
                ["git", "show", f"{commit}:{_PACKAGE}/{name}"], text=True, cwd=root
            )
            (home / "secrets_control" / name).write_text(
                src.replace(dotted, "secrets_control")
            )
    sys.path.insert(0, str(home))
    importlib.invalidate_caches()
    return load("secrets_control.engine")


def _pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))]


def _fastest(engines: list[Engine], text: str, reps: int, turn: int) -> list[float]:
    """Each engine's fastest of ``reps`` runs on ``text``, the engines
    interleaved rep by rep, their order rotated by ``turn``."""
    k = turn % len(engines)
    order = list(range(k, len(engines))) + list(range(k))
    best = [float("inf")] * len(engines)
    for _ in range(reps):
        for i in order:
            t0 = time.perf_counter()
            engines[i].find(text)
            best[i] = min(best[i], time.perf_counter() - t0)
    return best


def _judged(
    name: str,
    per_kb: list[float],
    ids: list,
    big: list,
    cost: list,
    classes: frozenset[str] | None = None,
) -> dict:
    """One engine's figures and checks; ``classes``: the 1 MB classes it is
    judged on (none: every one)."""
    out = dict(
        engine=name,
        pastes=len(per_kb),
        median_ms_per_kb=round(statistics.median(per_kb), 4),
        p99_ms_per_kb=round(_pct(per_kb, 0.99), 4),
        max_ms_per_kb=round(max(per_kb), 3),
        slowest=[
            dict(ms_per_kb=round(a, 3), id=b, kb=c)
            for a, (b, c) in sorted(zip(per_kb, ids), reverse=True)[:5]
        ],
        one_mb=big,
        cost_rows=dict(
            rows=len(cost), slowest=sorted(cost, key=lambda c: -c["ms_per_kb"])[:5]
        ),
    )
    out["cost_rows"]["failing"] = [
        c["id"] for c in cost if c["ms_per_kb"] > floors.TIME_P99_MS_PER_KB
    ]
    out["pass"] = dict(
        median=out["median_ms_per_kb"] <= floors.TIME_MEDIAN_MS_PER_KB,
        p99=out["p99_ms_per_kb"] <= floors.TIME_P99_MS_PER_KB,
        one_mb=all(
            b["s"] < floors.TIME_ONE_MB_SECONDS
            for b in big
            if classes is None or b["class"] in classes
        ),
        cost_rows=not out["cost_rows"]["failing"],
    )
    return out


def run(
    engines: list[Engine],
    stored: list[rowset.Row],
    cost_rows: list[rowset.Row] = (),
    reps: int = REPS,
    cost_reps: int = COST_REPS,
    one_mb_reps: int = ONE_MB_REPS,
    classes: list[frozenset[str] | None] | None = None,
) -> list[dict]:
    """One run: every engine on every text, interleaved; one verdict each.
    ``classes``: the 1 MB classes each is judged on (none: every one)."""
    n = len(engines)
    per_kb: list[list[float]] = [[] for _ in range(n)]
    ids = []
    for turn, r in enumerate(stored):
        kb = len(r.text.encode()) / 1024
        for i, s in enumerate(_fastest(engines, r.text, reps, turn)):
            per_kb[i].append(s * 1000 / kb)
        ids.append((r.id, round(kb, 1)))
    big: list[list[dict]] = [[] for _ in range(n)]
    for turn, row in enumerate(large.rows(sizes_kb=(1024,))):
        for i, s in enumerate(_fastest(engines, row.text, one_mb_reps, turn)):
            big[i].append(
                {
                    "id": row.id,
                    "class": row.extra["fmt"],
                    "kb": round(len(row.text) / 1024),
                    "s": round(s, 3),
                }
            )
    cost: list[list[dict]] = [[] for _ in range(n)]
    for turn, r in enumerate(cost_rows):
        kb = len(r.text.encode()) / 1024
        for i, s in enumerate(_fastest(engines, r.text, cost_reps, turn)):
            cost[i].append(dict(id=r.id, ms_per_kb=round(s * 1000 / kb, 3)))
    return [
        _judged(e.name, per_kb[i], ids, big[i], cost[i], classes and classes[i])
        for i, e in enumerate(engines)
    ]


def verdict(engine: dict, control: dict) -> str:
    """``void`` when the control misses a threshold, else pass or miss."""
    if not all(control["pass"].values()):
        return "void"
    return "pass" if all(engine["pass"].values()) else "miss"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--engine", default="secrets")
    ap.add_argument("--local", type=pathlib.Path, required=True)
    ap.add_argument("--control", default=CONTROL_COMMIT, help="commit of the control")
    ap.add_argument("--runs", type=int, default=RUNS)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args(argv)
    load1 = os.getloadavg()[0]
    if load1 > IDLE_LOAD and not args.force:
        print(
            f"box not idle (load {load1:.2f} > {IDLE_LOAD}); not judging",
            file=sys.stderr,
        )
        return 2
    stored = rowset.load(("stored",), args.local)
    cost_rows = [
        r
        for r in rowset.load(floors.FIXED_TIERS, args.local)
        if r.kind == "cost" and r.consumer == "grammar" and r.text
    ]
    missing = rowset.incomplete(
        stored + rowset.load(floors.FIXED_TIERS, args.local),
        ("stored", *floors.FIXED_TIERS),
    )
    if missing:
        print(json.dumps(dict(incomplete=missing), indent=1))
        return 1
    engines = [load(args.engine), control_engine(args.control)]
    judged_on = [None, control_classes(args.control)]
    runs = []
    for _ in range(args.runs):
        before = os.getloadavg()[0]
        engine, control = run(engines, stored, cost_rows, classes=judged_on)
        busy = before > IDLE_LOAD and not args.force
        runs.append(
            dict(
                verdict="void" if busy else verdict(engine, control),
                load_before=round(before, 2),
                load_after=round(os.getloadavg()[0], 2),
                engine=engine,
                control=control,
            )
        )
    verdicts = [r["verdict"] for r in runs]
    overall = "miss" if "miss" in verdicts else "void" if "void" in verdicts else "pass"
    reading = args.runs >= RUNS and args.control == CONTROL_COMMIT
    out = dict(
        verdict=overall,
        gate_reading=reading,
        reading=dict(
            reps=REPS,
            cost_reps=COST_REPS,
            one_mb_reps=ONE_MB_REPS,
            runs=args.runs,
            control=args.control,
            control_one_mb=sorted(judged_on[1] or ()),
            interleaved="per text, order rotated",
        ),
        forced=load1 > IDLE_LOAD,
        runs=runs,
    )
    print(json.dumps(out, indent=1))
    if out["forced"] or not reading:
        return 1
    return {"pass": 0, "miss": 1, "void": 3}[overall]


if __name__ == "__main__":
    sys.exit(main())
