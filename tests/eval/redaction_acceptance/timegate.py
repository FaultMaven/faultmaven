"""The time gate (D8): median ≤ 0.5 ms/KB and p99 ≤ 2 ms/KB on stored pastes,
and a 1 MB text under 2.0 s, on an idle box.

    python -m tests.eval.redaction_acceptance.timegate --engine main \\
        --local ~/.local/share/faultmaven-redactor-stageA/local [--reps 3]

The stored tier is local only (D5), so the gate reads it from ``--local``.
Each paste is timed ``--reps`` times and its fastest run is kept: the gate
measures the engine, not the scheduler. ms/KB is per paste at its true size,
so a fixed per-call cost on a short paste counts against the engine.
The 1 MB check runs every ``large.py`` text of about 1 MB. The fixed tiers'
cost rows (hostile inputs from review) are timed the same way, each judged
against the p99 rate.

The box must be idle: the gate refuses to judge when the one-minute load
average is above a quarter of the cores (a development box may host a VM
cluster that holds several cores for good; ``--force`` reports anyway,
marked). The gate runs one process, so free cores, not zero load, is what
keeps it from being descheduled.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import statistics
import sys
import time

from tests.eval.redaction_acceptance import floors, large, rowset
from tests.eval.redaction_acceptance.engines import Engine, load

IDLE_LOAD = (os.cpu_count() or 4) / 4


def _best(engine: Engine, text: str, reps: int) -> float:
    best = float("inf")
    for _ in range(reps):
        t0 = time.perf_counter()
        engine.find(text)
        best = min(best, time.perf_counter() - t0)
    return best


def _pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))]


def run(
    engine: Engine,
    stored: list[rowset.Row],
    reps: int = 3,
    cost_rows: list[rowset.Row] = (),
) -> dict:
    per_kb, slowest = [], []
    for r in stored:
        s = _best(engine, r.text, reps)
        kb = len(r.text.encode()) / 1024
        per_kb.append(s * 1000 / kb)
        slowest.append((s * 1000 / kb, r.id, round(kb, 1)))
    big = []
    for row in large.rows(sizes_kb=(1024,)):
        s = _best(engine, row.text, 1)
        big.append(dict(id=row.id, kb=round(len(row.text) / 1024), s=round(s, 3)))
    # Cost rows (the fixed tiers' hostile inputs from review): each at its true
    # size, judged against the p99 rate.
    cost = []
    for r in cost_rows:
        s = _best(engine, r.text, reps)
        cost.append(
            dict(id=r.id, ms_per_kb=round(s * 1000 / (len(r.text.encode()) / 1024), 3))
        )
    out = dict(
        engine=engine.name,
        pastes=len(per_kb),
        median_ms_per_kb=round(statistics.median(per_kb), 4),
        p99_ms_per_kb=round(_pct(per_kb, 0.99), 4),
        max_ms_per_kb=round(max(per_kb), 3),
        slowest=[
            dict(ms_per_kb=round(a, 3), id=b, kb=c)
            for a, b, c in sorted(slowest, reverse=True)[:5]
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
        one_mb=all(b["s"] < floors.TIME_ONE_MB_SECONDS for b in big),
        cost_rows=not out["cost_rows"]["failing"],
    )
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--engine", default="main")
    ap.add_argument("--local", type=pathlib.Path, required=True)
    ap.add_argument("--reps", type=int, default=3)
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
    out = run(load(args.engine), stored, args.reps, cost_rows)
    out["load_before"] = round(load1, 2)
    out["forced"] = load1 > IDLE_LOAD
    print(json.dumps(out, indent=1))
    return 0 if all(out["pass"].values()) and not out["forced"] else 1


if __name__ == "__main__":
    sys.exit(main())
