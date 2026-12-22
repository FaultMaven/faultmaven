"""Stage B3's two structure measures (plan 7 §7):

- ``broken_line``: ST rows scored with one line of each YAML run made
  unparseable. Each one-line neighbour of a run (a plain key and plain value
  that owns no lines after it, holding no labelled secret) is replaced in
  turn by ``<indent>bad: @x``, which libyaml reports on that line; a case
  passes when every labelled secret is still covered.
- ``yaml_share``: of a tier's text, the bytes in YAML-like runs, and of
  those, the bytes a composed region owns. The stored tier is private (D5),
  so this runs over ``--local`` only and prints aggregates.

``python -m tests.eval.redaction_acceptance.structure_gate --local DIR``
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
from typing import Callable, Iterable

from faultmaven.infrastructure.security.secrets import marks, structure

#: A one-line neighbour: a plain key, then a plain value on the same line.
NEIGHBOUR = re.compile(r"""^[ \t]*(?:- )?[\w.-]+:[ \t]+[^'"|>&*!{\[#\s][^#]*$""")
BREAKER = "bad: @x"


def _runs(text: str, lines: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """The YAML-like runs of two lines or more, as line ranges (the
    engine's run rule)."""
    out, n, i = [], len(lines), 0
    while i < n:
        if structure.YAML_LINE.match(text, *lines[i]):
            j = i + 1
            while j < n and (
                structure.YAML_LINE.match(text, *lines[j])
                or structure._BLANK.match(text, *lines[j])
            ):
                j += 1
            if j - i >= 2:
                out.append((i, j))
            i = j
        else:
            i += 1
    return out


def _indent(line: str) -> str:
    return line[: len(line) - len(line.lstrip())]


def broken_line(
    rows: Iterable, find: Callable[[str], list]
) -> tuple[int, int, list[str]]:
    """``(cases, passed, ids of rows with a failing case)``."""
    cases = passed = 0
    failing = []
    for r in rows:
        t = r.text
        lines = structure._lines(t)
        secret = {k for a, b in r.secrets for k in range(a, b)}
        row_ok = True
        for i, j in _runs(t, lines):
            for k in range(i, j):
                a, b = lines[k]
                line = t[a:b]
                if any(x in secret for x in range(a, b + 1)) or not NEIGHBOUR.match(
                    line
                ):
                    continue
                after = next(
                    (t[p:q] for p, q in lines[k + 1 :] if t[p:q].strip()), None
                )
                if after is not None and len(_indent(after)) > len(_indent(line)):
                    continue  # the line owns what follows it
                new = t[:a] + _indent(line) + BREAKER + t[b:]
                shift = len(_indent(line)) + len(BREAKER) - (b - a)
                covered = {x for s in find(new) for x in range(s.start, s.end)}
                cases += 1
                if all((x if x < a else x + shift) in covered for x in secret):
                    passed += 1
                else:
                    row_ok = False
        if not row_ok:
            failing.append(r.id)
    return cases, passed, failing


def yaml_share(texts: Iterable[str]) -> dict:
    """Bytes in YAML-like runs (of any length) and bytes a composed YAML
    region owns, over ``texts``."""
    total = run_bytes = owned = runs = 0
    real = structure.Regions._composed

    def composed(self, a, b, docs, i, j):
        nonlocal owned
        if any(not isinstance(n, structure.Scalar) for n in docs):
            owned += b - a
        return real(self, a, b, docs, i, j)

    structure.Regions._composed = composed
    try:
        for t in texts:
            total += len(t)
            regions = structure.Regions(
                t,
                t,
                marks.AtomIndex([]),
                0,
                lambda content, shapes: [],
                lambda content: [],
                lambda content: False,
            )
            lines, n, i = regions.lines, len(regions.lines), 0
            while i < n:
                if structure.YAML_LINE.match(t, *lines[i]):
                    j = i + 1
                    while j < n and (
                        structure.YAML_LINE.match(t, *lines[j])
                        or structure._BLANK.match(t, *lines[j])
                    ):
                        j += 1
                    while j - 1 > i and structure._BLANK.match(t, *lines[j - 1]):
                        j -= 1
                    run_bytes += lines[j - 1][1] - lines[i][0]
                    runs += 1
                    i = j
                else:
                    i += 1
            regions.read(len(t))
    finally:
        structure.Regions._composed = real
    return dict(
        texts_bytes=total,
        runs=runs,
        run_bytes=run_bytes,
        owned_bytes=owned,
        owned_share=round(owned / max(run_bytes, 1), 3),
    )


#: Rows whose breaking neighbour changes what is owned, by id and named
#: limit, one ``<limit> <id>`` a line: N3, a breaker opening a quote it never
#: closes (``properties.QUOTE_BREAKERS``), and N6, a tag on a key's line
#: above a block it is the node property of. Every other breaker is held to
#: zero: rule 3a (B4) stands a breaking value in.
BREAKING_NEIGHBOUR = (
    pathlib.Path(__file__).parent / "rows" / "breaking_neighbour_b4.txt"
)
#: The property takes minutes over every committed row; the gate runs it in
#: shards, two to a test file, since CI schedules whole files to workers.
SHARDS = 8


def breaking_neighbour_pins() -> dict[str, set[str]]:
    """The pinned ids, by limit."""
    out: dict[str, set[str]] = {"N3": set(), "N6": set()}
    for line in BREAKING_NEIGHBOUR.read_text().splitlines():
        if line and not line.startswith("#"):
            limit, rid = line.split()
            out[limit].add(rid)
    return out


def breaking_neighbour_shard(engine, shard: int) -> dict[str, tuple[set, set]]:
    """Over every ``SHARDS``-th committed case but the blind tier's (a gate the
    builder reads row by row is no place for it): for the quote breakers (N3)
    and every other breaker (N6's pins), the failing ids and the pinned."""
    from tests.eval.redaction_acceptance import properties, rowset

    rows = [r for r in rowset.load() if r.text and r.tier != "blind"]
    cases = [(r.id, r.text) for r in rows][shard::SHARDS]
    ids = {c[0] for c in cases}
    pins = breaking_neighbour_pins()
    out = {}
    for limit, breakers in (
        ("N3", properties.QUOTE_BREAKERS),
        ("N6", properties.OTHER_BREAKERS),
    ):
        failing = properties.ownership_breaking_neighbour(engine, cases, breakers)
        out[limit] = ({f[1] for f in failing}, pins[limit] & ids)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--local", required=True, type=pathlib.Path)
    ap.add_argument("--tier", default="stored")
    args = ap.parse_args(argv)
    path = args.local / f"{args.tier}.jsonl"
    texts = [json.loads(line)["text"] for line in path.open()]
    print(json.dumps(yaml_share(texts)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
