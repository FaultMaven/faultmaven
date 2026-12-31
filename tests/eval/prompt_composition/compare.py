"""Compare prompt versions by labelled replies: the gate (README.md).

``compare`` gives numbers only for replies that are like for like, against a
target and a margin written down first. ``tally`` counts any rows, and says what
is not like for like about them.
"""

from __future__ import annotations

import math
from typing import Any, Iterable, Mapping, NamedTuple, Optional

#: The README's table defines each. No other label is accepted.
LABELS = frozenset("RPLXCON")


class Outcome(NamedTuple):
    """What is counted: some labels, or a yes/no field; and which way is better."""

    labels: frozenset
    field: Optional[str]
    better: int

    def hit(self, row: Mapping[str, Any]) -> Optional[bool]:
        """Whether a reply has it; ``None`` when that was not labelled."""
        return row.get(self.field) if self.field else row.get("label") in self.labels


#: Reported apart, never added.
OUTCOMES = {
    "repeats": Outcome(frozenset("RP"), None, -1),
    "moved to logs": Outcome(frozenset("LX"), None, -1),
    "new kinds of check": Outcome(frozenset("CO"), None, +1),
    "says a sent file is missing": Outcome(frozenset(), "says_missing", -1),
    "asked for the output that holds the cause": Outcome(
        frozenset(), "asked_for_cause", +1
    ),
}


class Paired(NamedTuple):
    """One outcome of one version beside the baseline's: how many replies of
    how many, and on how many turns its share was lower or higher."""

    count: int
    replies: int
    base_count: int
    base_replies: int
    turns_lower: int
    turns_higher: int
    sign_p: float


class NotLikeForLike(ValueError):
    """The replies cannot be compared; the message says why."""


class Tally(NamedTuple):
    versions: dict[str, dict[str, Optional[Paired]]]
    not_like_for_like: list[str]


def sign_p(lower: int, higher: int) -> float:
    """The two-sided sign test's p; turns with equal shares do not count."""
    n = lower + higher
    tail = sum(math.comb(n, k) for k in range(min(lower, higher) + 1))
    return min(1.0, 2 * tail / 2**n)


def _objections(rows: list[Mapping[str, Any]], baseline: str) -> list[str]:
    """Why ``rows`` are not like for like; empty when they are."""
    found = []
    unknown = {str(row.get("label")) for row in rows} - LABELS
    if unknown:
        found.append(f"labels that are not in the rules: {sorted(unknown)}")
    results = {str(row.get("search_results")) for row in rows}
    if results != {"shared"}:
        found.append(f"replies did not share the same search results: {results}")
    sets = {str(row.get("label_set")) for row in rows}
    if len(sets) != 1:
        found.append(f"not labelled in one shuffled set: {sorted(sets)}")
    versions = {row["version"] for row in rows}
    if baseline not in versions or len(versions) < 2:
        found.append(f"no version beside the baseline {baseline!r}: {versions}")
    seen = {(row["turn"], row["version"]) for row in rows}
    lacking = {(t, v) for t, _ in seen for v in versions} - seen
    if lacking:
        found.append(f"turns that lack a version: {sorted(lacking)}")
    return found


def _paired(rows: list, base: list, outcome: Outcome) -> Optional[Paired]:
    """``None`` when a reply was not labelled for the outcome."""
    if any(outcome.hit(row) is None for row in rows + base):
        return None
    turns = {row["turn"] for row in rows} & {row["turn"] for row in base}

    def share(replies: list, turn: int) -> float:
        hits = [outcome.hit(row) for row in replies if row["turn"] == turn]
        return sum(hits) / len(hits)

    lower = sum(share(rows, t) < share(base, t) for t in turns)
    higher = sum(share(rows, t) > share(base, t) for t in turns)
    count, base_count = (sum(map(outcome.hit, replies)) for replies in (rows, base))
    return Paired(
        count, len(rows), base_count, len(base), lower, higher, sign_p(lower, higher)
    )


def tally(rows: Iterable[Mapping[str, Any]], baseline: str = "base") -> Tally:
    """Count the replies as they are. Not a result: read what it objects to."""
    rows = list(rows)

    def of(version: str) -> list:
        return [row for row in rows if row["version"] == version]

    counted = {
        version: {
            name: _paired(of(version), of(baseline), outcome)
            for name, outcome in OUTCOMES.items()
        }
        for version in sorted({row["version"] for row in rows} - {baseline})
    }
    return Tally(counted, _objections(rows, baseline))


class Result(NamedTuple):
    """``worse`` lists, by version, the outcomes other than the target whose
    share of replies got worse by more than the margin."""

    target: str
    margin: float
    versions: dict[str, dict[str, Optional[Paired]]]
    worse: dict[str, list[str]]


def compare(
    rows: Iterable[Mapping[str, Any]],
    *,
    baseline: str = "base",
    target: Optional[str] = None,
    margin: Optional[float] = None,
) -> Result:
    """Every outcome of each version beside the baseline's, or
    ``NotLikeForLike``. ``target`` is the outcome the change is meant to
    improve; ``margin`` is how much of the replies another may lose."""
    counted = tally(rows, baseline)
    objections = list(counted.not_like_for_like)
    if target not in OUTCOMES or margin is None:
        objections.append("no target and margin were written down first")
    elif None in [outcomes[target] for outcomes in counted.versions.values()]:
        objections.append(f"the target was not labelled: {target}")
    if objections:
        raise NotLikeForLike("; ".join(objections))

    def change(name: str, p: Paired) -> float:
        rise = p.count / p.replies - p.base_count / p.base_replies
        return rise * OUTCOMES[name].better

    worse = {
        version: [
            name
            for name, p in outcomes.items()
            if name != target and p is not None and change(name, p) < -margin
        ]
        for version, outcomes in counted.versions.items()
    }
    return Result(target, margin, counted.versions, worse)
