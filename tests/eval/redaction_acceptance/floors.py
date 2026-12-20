"""The owner's floors (D8, ruled 2026-12-20, before anything was scored).

They apply to the whole engine at stage B5; stages B1-B4 gate their own
parts' rows. Rows tagged with a ruling or a limit are held out of every floor
but idempotency until the owner rules (``Row.held_out``).

- Fixed rows (issue, review, corpus): every row not tagged passes. A row that
  moves from pass to fail needs a named reason, signed in the differential.
- Fresh blind set (500+ rows): at least 80% of positive rows fully redacted;
  at most 15% of negative rows get any credential span; at most 5% of rows
  cover a value that must stay clear.
- Planted tier: at least 90% of rows pass, every format at least 80% (free
  prose excepted: a named limit, still in the overall rate), and no row
  over-reads.
- Idempotency: no failure in any of the six styles, on any tier.
- Time: median <= 0.5 ms/KB and p99 <= 2 ms/KB on stored pastes, idle box;
  1 MB in under 2.0 s (``timegate.py``).
"""

from __future__ import annotations

import collections
from typing import Any

from tests.eval.redaction_acceptance import rowset
from tests.eval.redaction_acceptance.rowset import Row

FIXED_TIERS = ("issue", "review", "corpus")
BLIND_POSITIVE_REDACTED = 0.80
BLIND_NEGATIVE_ANY_SPAN = 0.15
BLIND_CLEAR_COVERED = 0.05
BLIND_MIN_ROWS = 500
PLANTED_PASS = 0.90
PLANTED_FORMAT_PASS = 0.80
#: Formats held out of the per-format floor, still counted in the overall
#: rate: credentials in free prose are a named limit (no key, no separator;
#: ruled by Fable consensus 2026-12-20).
PLANTED_FORMAT_EXEMPT = frozenset({"prose"})
PLANTED_OVERREAD = 0
IDEMPOTENCY_FAILURES = 0
TIME_MEDIAN_MS_PER_KB = 0.5
TIME_P99_MS_PER_KB = 2.0
TIME_ONE_MB_SECONDS = 2.0


def _rate(n: int, d: int) -> float | None:
    return None if d == 0 else n / d


#: Row kinds the row scorer leaves to another judge: wiring and process rows
#: to the tests ``wiring.md`` names, cost rows to the time gate
#: (``timegate.py`` judges each against the p99 rate).
UNSCORED_KINDS = frozenset({"wiring", "process", "cost"})


def _unscored_reason(r: Row, x: dict[str, Any]) -> str:
    """Why a fixed row has no verdict; only a reason starting ``kind `` or
    ``covered by`` lets the fixed floor hold."""
    why = x.get("why") or "unscored"
    named = (r.extra.get("existing_test") or "").split("::", 1)[0]
    if named and not (rowset.ROWS_DIR.parents[2] / named).exists():
        return "named covering test missing"  # a false claim never excuses a row
    if r.kind in UNSCORED_KINDS:
        return "kind " + r.kind
    if why.startswith("no text: covered by tests/") and "(file not on" not in why:
        return "covered by a named test"
    return why[:48]


def check(
    rows: list[Row], results: list[dict[str, Any]], tiers: tuple[str, ...] = ()
) -> dict[str, Any]:
    """Each floor's measured value and whether it holds on these results.

    Fails closed: a row with a missing measurement counts as the worst case
    (leaked, over-read, a span on a negative), a tier asked for in ``tiers``
    that loaded no rows fails its floor, and a row left unscored for any
    reason but its kind (``UNSCORED_KINDS``) keeps the fixed floor from
    holding. Held-out rows are out of every floor but idempotency, which the
    owner set on every row of every tier."""
    by_id = {r.id: r for r in rows}
    every = [(by_id[x["id"]], x) for x in results]
    scored = [(r, x) for r, x in every if not r.held_out]
    present = {r.tier for r in rows}
    out: dict[str, Any] = {}
    for tier in tiers:
        if tier not in present:
            out[f"tier:{tier}"] = dict(rows=0, holds=False, why="no rows loaded")
    loaded = set(by_id)
    for tier, ids in rowset.held_ids().items():
        if tier in tiers and not ids <= loaded:
            out[f"tier:{tier}:held"] = dict(
                rows=len(ids - loaded),
                holds=False,
                why="held-local rows not loaded: pass --local",
            )

    fixed = [(r, x) for r, x in scored if r.tier in FIXED_TIERS]
    if fixed:
        failing = [r.id for r, x in fixed if x["ok"] is False]
        unscored = collections.Counter(
            _unscored_reason(r, x) for r, x in fixed if x["ok"] is None
        )
        blocking = sum(
            n for k, n in unscored.items() if not k.startswith(("kind ", "covered by"))
        )
        out["fixed_all_pass"] = dict(
            rows=len(fixed),
            failing=len(failing),
            unscored=dict(unscored),
            holds=not failing and not blocking,
        )

    blind = [(r, x) for r, x in scored if r.tier == "blind" and r.consumer == "grammar"]
    if blind:
        pos = [x for r, x in blind if r.secrets]
        neg = [x for r, x in blind if not r.secrets]
        a = _rate(sum(1 for x in pos if x.get("leaked", True) is False), len(pos))
        b = _rate(sum(1 for x in neg if x.get("any_span", True)), len(neg))
        c = _rate(sum(1 for _, x in blind if x.get("covered_clear", True)), len(blind))
        out["blind"] = dict(
            rows=len(blind),
            positive_redacted=a,
            negative_any_span=b,
            clear_covered=c,
            holds=(
                len(blind) >= BLIND_MIN_ROWS
                and a is not None
                and a >= BLIND_POSITIVE_REDACTED
                and b is not None
                and b <= BLIND_NEGATIVE_ANY_SPAN
                and c is not None
                and c <= BLIND_CLEAR_COVERED
            ),
        )

    planted = [(r, x) for r, x in scored if r.tier == "planted"]
    if planted:
        per_fmt: dict[str, collections.Counter] = collections.defaultdict(
            collections.Counter
        )
        for r, x in planted:
            per_fmt[r.extra.get("fmt", "?")][x["ok"] is True] += 1
        fmt_rates = {f: c[True] / (c[True] + c[False]) for f, c in per_fmt.items()}
        rate = sum(1 for _, x in planted if x["ok"] is True) / len(planted)
        # An over-read: a clear label covered, or a span covering no labelled
        # secret (the tier's labels are the only secrets its pastes hold).
        over = sum(
            1
            for _, x in planted
            if x.get("covered_clear", True) or x.get("stray_span", True)
        )
        out["planted"] = dict(
            rows=len(planted),
            pass_rate=rate,
            formats={f: round(v, 3) for f, v in sorted(fmt_rates.items())},
            worst_format=min(
                (
                    (f, v)
                    for f, v in fmt_rates.items()
                    if f not in PLANTED_FORMAT_EXEMPT
                ),
                key=lambda kv: kv[1],
                default=None,
            ),
            overread=over,
            holds=rate >= PLANTED_PASS
            and all(
                v >= PLANTED_FORMAT_PASS
                for f, v in fmt_rates.items()
                if f not in PLANTED_FORMAT_EXEMPT
            )
            and over <= PLANTED_OVERREAD,
        )

    large = [(r, x) for r, x in every if r.tier == "large"]
    if large:
        out["large (plan 5.3; not a D8 floor)"] = dict(
            rows=len(large),
            failing=[r.id for r, x in large if x["ok"] is not True],
            holds=all(x["ok"] is True for _, x in large),
        )

    idem = [r.id for r, x in every if x.get("styles")]
    out["idempotency"] = dict(
        rows=len(every),
        failing=len(idem),
        holds=bool(every) and len(idem) <= IDEMPOTENCY_FAILURES,
    )
    return out
