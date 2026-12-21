"""The signed differential against ``main`` (plan 7 §5.6; D8).

    python -m tests.eval.redaction_acceptance.differential --candidate PATH \\
        [--baseline main] [--tiers ...] [--local DIR] [--reasons FILE] [--out FILE]

Two things need a named, signed reason, and the report counts rows that lack
one (never characters):

- a **loss**: a run of characters ``main`` covers that the candidate leaves
  clear, on any row of any tier (the "⊇-main" bar: where they differ the
  candidate is to over-redact, not to leak);
- a **regression**: a fixed-tier row (issue, review, corpus) that passes on
  ``main`` and fails on the candidate, a row tagged with a ruling or a limit
  included (a limit row ``main`` passes is a loss the owner signs, or a
  consensus the owner delegated, named as such in ``signed``).

Consumer rows are compared only once a consumer runs the candidate (stage C);
until then ``consumers.score`` runs ``main``'s grammar for every engine, and
the report counts them as not compared.

A reason is one JSON line in the reasons file::

    {"row": "C-1980-pgpassword", "text": "hunter2", "kind": "loss",
     "reason": "R12: a shell prefix before a non-client word is a .env value",
     "signed": "owner 2026-12-21"}

``text`` is the lost run (``kind: loss``) and is omitted for a regression.
``row`` may be a pattern (``C-1980-*``) only with a ``text``: a family of rows
losing the same run. A bare ``*``, or a pattern without ``text``, is refused,
as is a reason whose ``signed`` is empty. A reason that matches nothing is reported stale, so the
file cannot collect excuses for losses that no longer happen.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import pathlib
import sys
from dataclasses import dataclass

from tests.eval.redaction_acceptance import rowset
from tests.eval.redaction_acceptance.engines import Engine, load
from tests.eval.redaction_acceptance.score import score_grammar

FIXED_TIERS = ("issue", "review", "corpus")
REASONS = pathlib.Path(__file__).with_name("differential_reasons.jsonl")


@dataclass
class Reason:
    row: str
    kind: str
    reason: str
    signed: str
    text: str | None = None
    used: int = 0

    def __post_init__(self) -> None:
        if not self.signed or not self.reason:
            raise ValueError(f"{self.row}: a reason needs `reason` and `signed`")
        if any(c in self.row for c in "*?[") and (
            self.row.strip("*?[]") == "" or not self.text
        ):
            raise ValueError(
                f"{self.row}: a row pattern needs a literal stem and a `text`"
            )

    def covers(self, row_id: str, kind: str, text: str | None) -> bool:
        if kind != self.kind or not fnmatch.fnmatchcase(row_id, self.row):
            return False
        return self.text is None or self.text == text


def read_reasons(path: pathlib.Path) -> list[Reason]:
    if not path.exists():
        return []
    out = []
    for n, line in enumerate(path.read_text("utf-8").splitlines(), 1):
        if not line.strip():
            continue
        d = json.loads(line)
        try:
            out.append(
                Reason(
                    d["row"],
                    d["kind"],
                    d.get("reason", ""),
                    d.get("signed", ""),
                    d.get("text"),
                )
            )
        except ValueError as exc:
            raise ValueError(f"{path}:{n}: {exc}") from None
    return out


def _cov(spans) -> set[int]:
    return {k for a, b, _ in spans for k in range(a, b)}


def _runs(idx: set[int]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for k in sorted(idx):
        if out and out[-1][1] == k:
            out[-1] = (out[-1][0], k + 1)
        else:
            out.append((k, k + 1))
    return out


def run(
    baseline: Engine, candidate: Engine, rows: list[rowset.Row], reasons: list[Reason]
) -> dict:
    losses, regressions = [], []
    not_compared = 0
    for r in rows:
        if not r.text or r.consumer != "grammar":
            not_compared += r.consumer != "grammar"
            continue
        lost = _cov(baseline.find(r.text)) - _cov(candidate.find(r.text))
        lost = {k for k in lost if not r.text[k].isspace()}
        for a, b in _runs(lost):
            run_text = r.text[a:b]
            why = next((x for x in reasons if x.covers(r.id, "loss", run_text)), None)
            if why:
                why.used += 1
            losses.append(
                dict(
                    row=r.id,
                    tier=r.tier,
                    text=run_text[:80],
                    at=a,
                    reason=why.reason if why else None,
                )
            )
        if r.tier in FIXED_TIERS and r.kind != "cost":
            was = score_grammar(baseline, r)["ok"]
            now = score_grammar(candidate, r)["ok"]
            if was and now is False:
                why = next(
                    (x for x in reasons if x.covers(r.id, "regression", None)), None
                )
                if why:
                    why.used += 1
                regressions.append(dict(row=r.id, reason=why.reason if why else None))
    unexplained_loss_rows = sorted({x["row"] for x in losses if x["reason"] is None})
    unexplained_reg_rows = sorted(
        {x["row"] for x in regressions if x["reason"] is None}
    )
    return dict(
        baseline=baseline.name,
        candidate=candidate.name,
        rows=len(rows),
        loss_rows=len({x["row"] for x in losses}),
        unexplained_loss_rows=len(unexplained_loss_rows),
        regression_rows=len(regressions),
        unexplained_regression_rows=len(unexplained_reg_rows),
        stale_reasons=[x.row for x in reasons if x.used == 0],
        consumer_rows_not_compared=not_compared,
        passes=not unexplained_loss_rows and not unexplained_reg_rows,
        losses=losses,
        regressions=regressions,
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--baseline", default="main")
    ap.add_argument("--candidate", required=True)
    ap.add_argument("--tiers", default=",".join(rowset.COMMITTED_TIERS))
    ap.add_argument("--local", type=pathlib.Path)
    ap.add_argument("--reasons", type=pathlib.Path, default=REASONS)
    ap.add_argument("--out", type=pathlib.Path)
    args = ap.parse_args(argv)
    rows = rowset.load(args.tiers.split(","), args.local)
    missing = rowset.incomplete(rows, args.tiers.split(","))
    if missing:
        print(json.dumps(dict(incomplete=missing), indent=1))
        return 1
    out = run(
        load(args.baseline), load(args.candidate), rows, read_reasons(args.reasons)
    )
    if args.out:
        args.out.write_text(json.dumps(out, indent=1))
    summary = {k: v for k, v in out.items() if k not in ("losses", "regressions")}
    summary["stale_reasons"] = len(out["stale_reasons"])
    print(json.dumps(summary, indent=1))
    return 0 if out["passes"] else 1


if __name__ == "__main__":
    sys.exit(main())
