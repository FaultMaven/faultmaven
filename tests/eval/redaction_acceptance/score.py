"""Score an engine on the acceptance rows: rows, never characters.

    python -m tests.eval.redaction_acceptance.score --engine main \\
        [--tiers issue,review,corpus,blind] [--local DIR] [--out results.jsonl]

A grammar row passes when every secret character is covered, no clear
character is, and two passes agree in all six styles (``styles.STYLES``).
Kind-specific rules:

- ``overread`` with no labels: no credential span at all;
- ``structure``: the clear labels name delimiters, so their quotes count;
- ``coreference``: each secret span is exactly one span of its own;
- ``cost``: not scored per row (wall-clock thresholds flipped between runs);
  the time gate (``timegate.py``) and the step cap score cost.

Consumer rows (``C1``..``C7``) are scored by ``consumers.py``. Floors are the
owner's (D8, 2026-12-20), set before anything was scored: ``floors.py``.
"""

from __future__ import annotations

import argparse
import collections
import json
import pathlib
import signal
import sys
from typing import Any

from tests.eval.redaction_acceptance import floors, rowset
from tests.eval.redaction_acceptance.engines import NETWORK_TYPES, Engine, load
from tests.eval.redaction_acceptance.styles import STYLES

IDEMPOTENT_KINDS = frozenset(
    {"leak", "loss", "overread", "control", "structure", "coreference", "idempotency"}
)
ROW_SECONDS = 30


class _Timeout(BaseException):  # an engine catching Exception cannot swallow it
    pass


def _alarm(*_: Any) -> None:
    raise _Timeout()


def idempotency_failures(engine: Engine, text: str) -> list[str]:
    """The styles in which a second pass changes the first pass's output."""
    failed = []
    for name, mark in STYLES.items():
        try:
            once = engine.redact(text, mark)
            if engine.redact(once, mark) != once:
                failed.append(name)
        except Exception as exc:  # an engine that raises fails the style
            failed.append(f"{name}:raised {type(exc).__name__}")
    return failed


def score_grammar(engine: Engine, row: rowset.Row) -> dict[str, Any]:
    """One row's verdict; the alarm covers every engine call the row makes
    (finding, the six styles' redactions, the cap check)."""
    signal.signal(signal.SIGALRM, _alarm)
    signal.alarm(ROW_SECONDS)
    try:
        return _score_grammar(engine, row)
    except _Timeout:
        return _failed(f"timeout>{ROW_SECONDS}s")
    finally:
        signal.alarm(0)


def _score_grammar(engine: Engine, row: rowset.Row) -> dict[str, Any]:
    text = row.text
    try:
        spans = engine.find(text)
    except Exception as exc:  # an engine that raises fails the row
        return _failed(f"raised {type(exc).__name__}: {exc}"[:120])
    keep_network = row.kind == "coreference"
    # A network span hides a secret's characters as well as any (`3257-2`: an
    # address inside a password), and is no over-read of the secret finder's.
    hidden = {k for a, b, _ in spans for k in range(a, b)}
    spans = [s for s in spans if keep_network or s[2] not in NETWORK_TYPES]
    ambiguous = {k for a, b in row.extra.get("ambiguous", ()) for k in range(a, b)}
    covered: set[int] = set()
    for start, end, _ in spans:
        covered.update(range(start, end))
    quotes = row.kind in rowset.STRUCTURE_KINDS
    missed = sorted(row.chars("secrets") - hidden)
    hit = sorted(row.chars("clear", quotes=quotes) & covered)
    why: list[str] = []
    if missed:
        why.append("leaks " + "".join(text[k] for k in missed)[:40])
    if hit:
        why.append("covers clear " + "".join(text[k] for k in hit)[:40])
    if row.kind == "overread" and not row.secrets and not row.clear and spans:
        why.append("covers " + text[spans[0][0] : spans[0][1]][:40])
    if row.kind == "coreference":
        own = {(a, b) for a, b, _ in spans}
        for a, b in row.secrets:
            if (a, b) not in own:
                why.append(f"no own span for {text[a:b][:20]}")
    if row.kind == "cost":
        return dict(ok=None, why="judged by the time gate (timegate.py)")
    failed_styles: list[str] = []
    if row.kind in IDEMPOTENT_KINDS:
        failed_styles = idempotency_failures(engine, text)
        if failed_styles:
            why.append("not idempotent: " + ",".join(failed_styles))
    secret = row.chars("secrets", quotes=True)
    if (
        row.tier == "large"
        and engine.reached_cap is not None
        and engine.reached_cap(text)
    ):
        why.append("reached the whole-call cap")
    return dict(
        ok=not why,
        why="; ".join(why),
        styles=failed_styles,
        leaked=bool(missed),
        covered_clear=bool(hit),
        any_span=any(set(range(a, b)) - ambiguous for a, b, _ in spans),
        # a span covering no labelled secret: an over-read on a tier whose
        # labels are the only secrets (stored, planted)
        stray_span=any(
            not (set(range(a, b)) & (secret | ambiguous)) for a, b, _ in spans
        ),
    )


def _failed(why: str) -> dict[str, Any]:
    """A row the engine could not score fails every floor it is in."""
    return dict(
        ok=False,
        why=why,
        error=True,
        styles=["not scored"],
        leaked=True,
        covered_clear=True,
        any_span=True,
        stray_span=True,
    )


def score(engine: Engine, rows: list[rowset.Row]) -> list[dict[str, Any]]:
    results = []
    for row in rows:
        out: dict[str, Any] = dict(
            id=row.id, tier=row.tier, consumer=row.consumer, kind=row.kind, tag=row.tag
        )
        if not row.text and row.consumer == "grammar":
            out.update(ok=None, why="no text")
        elif row.consumer == "grammar":
            out.update(score_grammar(engine, row))
        else:
            from tests.eval.redaction_acceptance import consumers

            out.update(consumers.score(row, engine))
        results.append(out)
    return results


def summarise(
    rows: list[rowset.Row], results: list[dict[str, Any]], tiers: tuple[str, ...] = ()
) -> dict[str, Any]:
    by_id = {r.id: r for r in rows}
    by_tier: dict[str, collections.Counter] = collections.defaultdict(
        collections.Counter
    )
    for res in results:
        row = by_id[res["id"]]
        bucket = "held" if row.held_out else "fixed"
        state = {True: "pass", False: "fail", None: "unscored"}[res["ok"]]
        by_tier[f"{row.tier}/{row.consumer}"][f"{bucket}:{state}"] += 1
    return dict(
        tiers={k: dict(v) for k, v in sorted(by_tier.items())},
        floors=floors.check(rows, results, tiers),
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--engine", default="main")
    ap.add_argument("--tiers", default=",".join(rowset.COMMITTED_TIERS))
    ap.add_argument("--local", type=pathlib.Path, help="directory of the local tiers")
    ap.add_argument("--out", type=pathlib.Path)
    ap.add_argument("--rows", help="only these comma-separated row ids")
    args = ap.parse_args(argv)
    rows = rowset.load(args.tiers.split(","), args.local)
    if args.rows:
        wanted = set(args.rows.split(","))
        rows = [r for r in rows if r.id in wanted]
    engine = load(args.engine)
    results = score(engine, rows)
    if args.out:
        args.out.write_text("".join(json.dumps(r) + "\n" for r in results))
    summary = summarise(rows, results, tuple(args.tiers.split(",")))
    json.dump(summary, sys.stdout, indent=1)
    print()
    return (
        0 if all(f.get("holds") is not False for f in summary["floors"].values()) else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
