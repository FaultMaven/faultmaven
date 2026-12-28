"""The time gate (D8): median ≤ 0.5 ms/KB and p99 ≤ 2 ms/KB on stored pastes,
a 1 MB text under 2.0 s, every cost row at most the p99 rate, and no figure
over the control's by more than the regression line allows.

    python -m tests.eval.redaction_acceptance.timegate --engine secrets \\
        --local ~/.local/share/faultmaven-redactor-stageA/local

The stored tier is local only (D5), so the gate reads it from ``--local``.
ms/KB is per paste at its true size, so a fixed per-call cost on a short
paste counts against the engine. The fixed tiers' cost rows are hostile
inputs from review; the 1 MB texts are every class of ``large.py``.

How it is read (stage C consensus with Fable, owner delegated). The gate it
replaces read wall-clock and gave the same head a p99 of 1.56 and 2.19 a few
minutes apart. This one is paired:

- The control (``CONTROL_COMMIT``, the finder as merged at stage B6, through
  stages C, D and E) is timed beside the engine, text by text, the two
  alternating, in the thread's own CPU time, so a slow moment falls on both.
- A text's figure is (engine's fastest / control's fastest, same moment) times
  the control's frozen reference for that text: its fastest over three quiet
  runs (``--freeze``), kept beside the stored tier, its digest here.
- A reading is ``RUNS`` (3) runs; each text takes its run of median ratio.
  There is one verdict: no void run, no second reading of a head.
- The reference reads lower than the old gate did, so the absolute limits
  alone would pass a slowdown of a third. ``REGRESSION``: over 1.05x the
  control on the median or p99, or 1.10x on a cost row or a 1 MB text, is a
  miss.
- The garbage collector is off while timing: it falls on one side at random.
  What it costs is checked apart, by count: the engine may cause at most
  ``COLLECTIONS`` times the control's collections over the stored tier.
- Raw figures are printed beside the paired ones, for the reader.
- One text over its line, every aggregate (median, p99, cost) within its own,
  may be settled by the work done instead (stage C consensus with Fable, after
  one such miss): its function calls and its regex method calls are each at
  most 1.05x the control's, and the patterns new, changed or called a different
  number of times take under 2% of its reading, measured beside the unchanged
  ones; over that, it is read again, paired, nine times each way. Over 1.05x on
  a count is a miss whatever the clock says, and so are two texts over. It is
  recorded as a miss settled by work.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import gc
import hashlib
import importlib
import json
import multiprocessing
import os
import pathlib
import statistics
import subprocess
import sys
import tempfile
import time

from tests.eval.redaction_acceptance import floors, large, rowset
from tests.eval.redaction_acceptance.engines import Engine, load

#: Runs of each text by each engine in one run, by the kind of text.
REPS = {"stored": 5, "cost": 15, "one_mb": 3}
RUNS = 3
#: The control: the secrets package at stage B6's merge.
CONTROL_COMMIT = "82d07e45f"
#: How far over the control a figure may be.
REGRESSION = {"median": 1.05, "p99": 1.05, "cost": 1.10, "one_mb": 1.10}
COLLECTIONS = 1.05
#: The frozen reference (``--freeze``), beside the stored tier, and its digest.
REFERENCE = "timegate_reference.json"
REFERENCE_SHA256 = "f236a97a25064d36d3832ffcaae1a5fdaf86f1ad6afa608b35de330a529e675c"
#: Processes timing side by side, a share of the texts each.
SHARDS = min(8, max(1, (os.cpu_count() or 2) // 4))
_PACKAGE = "faultmaven/infrastructure/security/secrets"

#: One text's timings in one run: kind, KB, and each side's fastest in ms.
Timing = dict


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


def texts(local: pathlib.Path) -> list[tuple[str, str, str]]:
    """Every text the gate times: its kind, id and text."""
    out = [("stored", r.id, r.text) for r in rowset.load(("stored",), local)]
    out += [
        ("cost", r.id, r.text)
        for r in rowset.load(floors.FIXED_TIERS, local)
        if r.kind == "cost" and r.consumer == "grammar" and r.text
    ]
    return out + [("one_mb", r.id, r.text) for r in large.rows(sizes_kb=(1024,))]


def time_pair(
    engine: Engine, control: Engine, rows: list[tuple[str, str, str]]
) -> dict[str, Timing]:
    """Each text's fastest run by each side, the two alternating."""
    out: dict[str, Timing] = {}
    sides = (engine.find, control.find)
    gc.collect()
    gc.freeze()
    gc.disable()
    try:
        for k, (kind, id_, text) in enumerate(rows):
            best = [float("inf")] * 2
            for rep in range(REPS[kind]):
                first = (rep + k) % 2
                for side in (first, 1 - first):
                    t0 = time.thread_time_ns()
                    sides[side](text)
                    took = time.thread_time_ns() - t0
                    best[side] = min(best[side], took / 1e6)
            kb = len(text.encode()) / 1024
            out[id_] = dict(kind=kind, kb=kb, engine=best[0], control=best[1])
            if k % 50 == 0:
                gc.collect()
    finally:
        gc.enable()
        gc.unfreeze()
    return out


def collections(engine: Engine, rows: list[tuple[str, str, str]]) -> int:
    """How often the collector runs while ``engine`` reads the stored tier."""
    gc.collect()
    before = sum(s["collections"] for s in gc.get_stats())
    for kind, _, text in rows:
        if kind == "stored":
            engine.find(text)
    return sum(s["collections"] for s in gc.get_stats()) - before


def _pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))]


def median_run(runs: list[dict[str, Timing]]) -> dict[str, Timing]:
    """Each text's timings in its run of median ratio."""
    return {
        id_: sorted((r[id_] for r in runs), key=lambda t: t["engine"] / t["control"])[
            (len(runs) - 1) // 2
        ]
        for id_ in runs[0]
    }


def figures(ms: dict[str, float], timings: dict[str, Timing]) -> dict:
    """The gate's figures for one side: ``ms`` is each text's time."""
    by: dict[str, dict[str, float]] = {"stored": {}, "cost": {}, "one_mb": {}}
    for id_, t in timings.items():
        rate = ms[id_] / 1000 if t["kind"] == "one_mb" else ms[id_] / t["kb"]
        by[t["kind"]][id_] = rate
    stored = list(by["stored"].values())
    return dict(
        median=statistics.median(stored),
        p99=_pct(stored, 0.99),
        cost=by["cost"],
        one_mb=by["one_mb"],
    )


def judge(timings: dict[str, Timing], reference: dict[str, float]) -> dict:
    """The verdict on ``timings`` against the frozen ``reference`` (ms)."""
    if set(timings) != set(reference):
        raise ValueError("the reference was frozen over other texts; freeze it again")
    paired = {i: t["engine"] / t["control"] * reference[i] for i, t in timings.items()}
    engine, control = figures(paired, timings), figures(reference, timings)
    raw = figures({i: t["engine"] for i, t in timings.items()}, timings)
    limits = dict(
        median=floors.TIME_MEDIAN_MS_PER_KB,
        p99=floors.TIME_P99_MS_PER_KB,
        cost=floors.TIME_P99_MS_PER_KB,
        one_mb=floors.TIME_ONE_MB_SECONDS,
    )
    misses, shown = [], {}
    for name, limit in limits.items():
        mine, theirs = engine[name], control[name]
        if not isinstance(mine, dict):
            mine, theirs = {"": mine}, {"": theirs}
        for id_, x in mine.items():
            if x > limit:
                misses.append(f"{name} {id_}: {x:.3f} over the limit {limit}")
            if x > theirs[id_] * REGRESSION[name]:
                misses.append(f"{name} {id_}: {x / theirs[id_]:.3f}x the control")
        worst = max(mine, key=mine.__getitem__)
        shown[name] = dict(
            paired=round(mine[worst], 4),
            control=round(theirs[worst], 4),
            ratio=round(max(mine[i] / theirs[i] for i in mine), 3),
            raw=round(max(raw[name].values()) if worst else raw[name], 4),
        )
    return dict(verdict="miss" if misses else "pass", misses=misses, figures=shown)


def _shard(job: tuple[str, str, int]) -> tuple[dict[str, Timing], list[int]]:
    """One process's share of one run, and its collections by each side."""
    name, local, k = job
    engine, control = load(name), control_engine()
    rows = texts(pathlib.Path(local))[k::SHARDS]
    out = time_pair(engine, control, rows)
    return out, [collections(e, rows) for e in (engine, control)]


def one_run(name: str, local: pathlib.Path) -> tuple[dict[str, Timing], list[int]]:
    spawn = multiprocessing.get_context("spawn")
    out: dict[str, Timing] = {}
    counts = [0, 0]
    with concurrent.futures.ProcessPoolExecutor(SHARDS, mp_context=spawn) as pool:
        jobs = [(name, str(local), k) for k in range(SHARDS)]
        for part, seen in pool.map(_shard, jobs):
            out |= part
            counts = [a + b for a, b in zip(counts, seen)]
    return out, counts


def freeze(local: pathlib.Path) -> str:
    """Write the control's fastest over ``RUNS`` runs; the file's digest."""
    runs = [one_run("secrets", local)[0] for _ in range(RUNS)]
    ms = {i: min(r[i]["control"] for r in runs) for i in sorted(runs[0])}
    body = json.dumps(dict(control=CONTROL_COMMIT, ms=ms), indent=0).encode()
    (local / REFERENCE).write_bytes(body)
    return hashlib.sha256(body).hexdigest()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--engine", default="secrets")
    ap.add_argument("--local", type=pathlib.Path, required=True)
    ap.add_argument("--freeze", action="store_true", help="time the reference")
    args = ap.parse_args(argv)
    missing = rowset.incomplete(
        rowset.load(("stored", *floors.FIXED_TIERS), args.local),
        ("stored", *floors.FIXED_TIERS),
    )
    if missing:
        print(json.dumps(dict(incomplete=missing), indent=1))
        return 1
    if args.freeze:
        print(freeze(args.local))
        return 0
    body = (args.local / REFERENCE).read_bytes()
    frozen = json.loads(body)
    known = hashlib.sha256(body).hexdigest() == REFERENCE_SHA256
    load_before = os.getloadavg()[0]
    runs = [one_run(args.engine, args.local) for _ in range(RUNS)]
    out = judge(median_run([r for r, _ in runs]), frozen["ms"])
    mine, theirs = runs[0][1]
    if mine > theirs * COLLECTIONS:
        out["misses"].append(f"collections: {mine} against the control's {theirs}")
        out["verdict"] = "miss"
    out |= dict(
        gate_reading=known and frozen["control"] == CONTROL_COMMIT,
        collections=dict(engine=mine, control=theirs),
        load=[round(load_before, 1), round(os.getloadavg()[0], 1)],
    )
    print(json.dumps(out, indent=1))
    return 0 if out["verdict"] == "pass" and out["gate_reading"] else 1


if __name__ == "__main__":
    sys.exit(main())
