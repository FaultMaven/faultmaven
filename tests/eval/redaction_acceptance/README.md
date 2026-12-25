# Redaction acceptance set (plan 7, stage A)

The rows and harness that judge a redaction engine: `main` today, and the
single-pass engine plan 7 builds in stages B1–B5. Nothing here changes product
code. The unit test `tests/unit/infrastructure/security/test_redaction_acceptance_set.py`
checks that the rows are well formed and safe to publish, and runs positive
controls: an engine built to break the row scorer, six-style idempotency,
atoms in key position, ownership invariance, cap stability, the step counter,
the fail-closed floors and the differential's reasons, each made to fail. The
scores come from the commands below. Each exits non-zero when what it judges
fails.

## Tiers

| Tier | Where | Rows | What a row is |
|---|---|---|---|
| `issue` | `rows/issue.*.jsonl` | 930 | one per assertion in a filed issue, grammar and consumers |
| `review` | `rows/review.jsonl` | 181 | one per review finding on the redactor PRs, plus plan 7's own constructions (`rc1-*`, `rc4-1`) |
| `corpus` | `rows/corpus.jsonl` | 811 | the shape corpus and #1980's positive and negative rows |
| `blind` | `rows/blind.*.jsonl` | 659 | written fresh, by scenario, without sight of any engine; about half negative (`BLIND-README.md`) |
| `stored`, `turn`, `planted` | local only (D5) | — | real stored pastes, user turns and runbooks, and pastes with a planted credential, built by `local_tiers.py` into a directory outside any git tree |
| `large` | generated | 35 | `large.py`: seven realistic formats, 10 KB to 1 MB |

A row holds `secrets` and `clear` as character spans. The rulings
(R1–R13, D7, D11–D19) were made on 2026-12-20 by consensus with Fable, to whom
the owner delegated them; each ruled row carries the ruled label, and the
ledger records the resolution. A row tagged `{"limit": …}` is a named limit:
scored and listed, out of every floor but idempotency. `relabels.jsonl` records every
label changed from the issue's original text, and why.

The values are synthetic and written as they are. The pre-commit secret hooks
know them through `.secrets.baseline` (detect-secrets keeps scanning the files
and flags any value not recorded there) and a per-hook `exclude` for the
grep-only hooks. A value GitHub push protection flags was bypassed, value by
value, with the reason "used in tests" on the owner's word, after its origin
or its form showed it is no credential (PR #3521).

## Commands

```bash
python -m tests.eval.redaction_acceptance.score --engine main \
    --tiers issue,review,corpus,blind,stored,turn,planted --local DIR   # rows + D8 floors
python -m tests.eval.redaction_acceptance.properties --engine main --local DIR --excuse cap_stable  # the plan 7 properties, six styles; main has no cap
python -m tests.eval.redaction_acceptance.bounds --engine main          # 205 hostile shapes grow linearly
python -m tests.eval.redaction_acceptance.timegate --engine secrets --local DIR   # median, p99, 1 MB, cost rows; paired with stage B6's finder, one verdict
python -m tests.eval.redaction_acceptance.differential --candidate PATH # signed losses against main
python -m tests.eval.redaction_acceptance.local_tiers --out DIR         # rebuild the local tiers
```

An engine is `main`, a module name, or a `.py` path exposing
`find_secrets(text) -> [(start, end, type)]`. An engine with a whole-call cap
also exposes `steps(text)` (the cap's counter, judged with time, never
instead of it), `find_secrets_capped(text, cap)` or a `cap=` keyword (cap
stability), and `reached_cap(text)` (no `large` text may reach it); it may
expose its own `TOKEN_PREFIX_RE` and `SHAPE_PARTS`. Consumer rows (C1–C7) run
each consumer's own entry point (`consumers.py`, `rows/consumer_checks.json`):
all but C5 with `--engine secrets`, the finder they run on (C7 reads its header
names), and C5 with `--engine main`, the grammar it keeps until stage E.
C3 has a scorer and no rows yet: its unit tests hold it. `wiring.md` lists the issues whose fix is
wiring, with the test that covers each. Cost rows are judged by the time gate
(each against the p99 rate), not by the row scorer.

## Floors (D8, set before anything was scored)

`floors.py` holds them, and fails closed: a missing measurement counts as the
worst case, a tier asked for that loaded no rows fails, and a fixed row left
unscored for any reason but its kind keeps the fixed floor from holding.
Tagged rows are out of every floor but idempotency, which covers every row.

Fixed tiers: every untagged row passes, and a row that
moves from pass to fail needs a signed reason in `differential_reasons.jsonl`
(tagged rows included: a limit row `main` passes is a loss the owner signs, or a consensus the owner
delegated, named as such in `signed`).
Blind: ≥ 80% of positive rows fully redacted, ≤ 15% of negatives with any
span, ≤ 5% of rows covering a clear value. Planted: ≥ 90% overall, every
format ≥ 80%, 0 over-read. Idempotency: 0 failures in six styles. Time:
median ≤ 0.5 ms/KB, p99 ≤ 2 ms/KB, 1 MB under 2.0 s, and at most 1.05x the control
(median, p99) or 1.10x (a cost row, a 1 MB text); how it is read is in `timegate.py`.

The blind tier stays blind. Report it only as aggregates, and do not open it
while building an engine.
