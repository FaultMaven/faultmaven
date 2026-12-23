"""Stage B2's unit rows (plan 7 §7): the key rule and the value rule judged
apart from any reader.

    python -m tests.eval.redaction_acceptance.units [--write]

Two kinds, in ``rows/units.jsonl``:

- ``value``: a key, a value and the verdict, cut from a committed text row
  (never a blind one: that tier stays unseen while an engine is built). A
  cut is a key, a separator, then a labelled span that is the whole value
  as written: a secret span gives ``secret: true``, a clear span ``false``.
  A cut is dropped when a token shape covers the value (the shapes judge
  it), when its row belongs only to a part that owns the pair
  (``OWNED_ELSEWHERE``: an argv word, a parsed structure), when the key is a
  name/value pair's ``value`` (R9), when the value is a URL's userinfo or
  crosses a line, and when ``EXCLUDED`` names the cut with its reason;
- ``rows/rules.jsonl``, labelled by truth: ``key`` rows (a key and the type
  it names, or null: the 106 keys main's three procedures disagree on, the
  parity keys, the stored census, the ruling's probes, a leak row beside
  each descriptor and adjacent-word exclusion), each label written by a
  labeller who saw neither the rule nor the rows, and overridden only by a
  ruling whose reason the row's ``why`` holds; and ``value`` rows (each
  exemption form's exemplar beside its leak row). A row the rules get wrong
  is tagged with its named limit or cost, never relabelled to match.

``--write`` rewrites ``units.jsonl`` from the rows; without it the command
prints what the cut would change and exits non-zero if anything would.
The unit test asserts the file equals the cut, so a relabelled row moves
its unit, and that every untagged unit passes.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any

from tests.eval.redaction_acceptance import rowset

UNITS = rowset.ROWS_DIR / "units.jsonl"
RULES = rowset.ROWS_DIR / "rules.jsonl"
#: Parts that own a key/value pair when no KY or VL part is named: their
#: stage's rows judge the pair.
OWNED_ELSEWHERE = frozenset({"AV", "ST", "SH", "CR"})
#: Cuts the pattern takes that are no key and value, by (row id, key).
EXCLUDED: dict[tuple[str, str], str] = {
    ("C-1980neg-54", "password"): "`using password` names a flag, not a password",
    ("C-1980neg-55", "password"): "`using password` names a flag, not a password",
    ("C-corpus-134", "admin"): "HAProxy `stats auth user:password`: a username",
    ("C-corpus-141", "admin"): "`curl -u user:password`: a username (AV)",
    (
        "I-3514-con-56",
        "app[1]",
    ): "a syslog record prefix, then the value on the next line (LN)",
    ("b6-ref-4", "bob"): "`curl -u user:password`: a username (AV)",
    ("b6-ref-12", "str"): "an annotation's type, before the value",
    ("b6-form-15", "session"): "a cookie's own name (``forms.cookies``)",
    ("b6-form-16", "sid"): "a cookie's own name (``forms.cookies``)",
    ("b6-form-57", "key"): "its key is the pair `app key`, not `key`",
    ("b6-rev-17", "default"): "a call's argument, under the pair before it",
    ("b6-rev-24", "session"): "a cookie's own name (``forms.cookies``)",
    ("b6-rev-26", "session"): "a cookie's own name (``forms.cookies``)",
    ("b6-rev-27", "JSESSIONID"): "a cookie's own name (``forms.cookies``)",
    ("b6-rev-43", "REDIS_ENDPOINT"): "a Secret's data: its base64 holds a login",
    ("b6-form-81", "default"): "a call's argument, under the pair before it",
    ("b4-r5-w1-3", "password"): "the opening of a reference, not the whole value",
    ("b4-r5-m3-1", "key"): "its key is the pair `api key`, not `key`",
}

#: A key, an optional closing quote, a separator and an optional opening
#: quote, ending where the labelled span starts.
_LEFT = re.compile(
    r"""(?:^|(?<=[\s{,(\[;&?]))(["']?)([A-Za-z_][\w.\-\[\]]{0,80})\1"""
    r"""[ \t]*(?:=>|:=|=|:)[ \t]*["']?$"""
)
#: What may follow a whole value.
_VALUE_END = frozenset(" \t\r\n\"',;)}]&")


def _shape_covered(text: str, start: int, end: int) -> bool:
    """Whether a token shape alone (no reader of keys) covers the value."""
    from faultmaven.infrastructure.security.secrets.engine import READERS

    for shape in READERS:
        group = "secret" if shape.span == "secret" else 0
        for m in shape.regex.finditer(text):
            a, b = m.span(group)
            if a <= start and end <= b:
                return True
    return False


def cut(rows: list[rowset.Row] | None = None) -> list[dict[str, Any]]:
    """The value units of the committed non-blind grammar rows, in row order,
    one per distinct (key, value, query)."""
    rows = rowset.load() if rows is None else rows
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, bool]] = set()
    for r in rows:
        if r.tier == "blind" or r.consumer != "grammar" or not r.text:
            continue
        part = set(r.extra.get("part") or ())
        if part & OWNED_ELSEWHERE and not part & {"KY", "VL"}:
            continue
        for which in ("secrets", "clear"):
            for start, end in getattr(r, which):
                unit = _cut_one(r, start, end, which == "secrets")
                if unit is None:
                    continue
                k = (unit["key"], unit["value"], unit["query"])
                if k not in seen:
                    seen.add(k)
                    out.append(unit)
    return out


def _cut_one(r: rowset.Row, start: int, end: int, secret: bool):
    text = r.text
    value = text[start:end]
    if "\n" in value or text[end : end + 1] not in _VALUE_END | {""}:
        return None
    m = _LEFT.search(text, text.rfind("\n", 0, start) + 1, start)
    if m is None:
        return None
    key = m.group(2)
    if key.lower() == "value" or (r.id, key) in EXCLUDED:
        return None
    if _shape_covered(text, start, end):
        return None
    query = m.start(2) > 0 and text[m.start(2) - 1] in "?&"
    tag = r.tag or {}
    return {
        "kind": "value",
        "row": r.id,
        "key": key,
        "value": value,
        "query": query,
        "secret": secret,
        "tag": tag.get("limit") or tag.get("ruling"),
    }


def read(path=UNITS) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def write(units: list[dict[str, Any]], path=UNITS) -> None:
    with open(path, "w", encoding="utf-8") as f:
        for u in units:
            f.write(json.dumps(u, ensure_ascii=False) + "\n")


def wrong(row: dict[str, Any]) -> bool:
    """Whether the rules get ``row`` (a unit or a rule row) wrong."""
    from faultmaven.infrastructure.security.secrets.keys import key_info
    from faultmaven.infrastructure.security.secrets.values import judge

    if row["kind"] == "key":
        info = key_info(row["key"], query=row.get("query", False))
        return (info.type if info else None) != row["type"]
    got = judge(
        row["key"],
        row["value"],
        sql=row.get("sql", False),
        query=row.get("query", False),
    )
    return (got is not None) != row["secret"]


def failures(units, rules) -> list[str]:
    """Each untagged unit or rule row the rules get wrong."""
    return [
        f"{r['kind']} {r.get('row', '')} {r['key']!r}={r.get('value', r.get('type'))!r}"
        for r in list(units) + list(rules)
        if not r["tag"] and wrong(r)
    ]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--write", action="store_true")
    args = ap.parse_args(argv)
    units = cut()
    if args.write:
        write(units)
        print(f"{len(units)} units written to {UNITS}")
        return 0
    old = read() if UNITS.exists() else []
    if old != units:
        print(f"units.jsonl differs from the cut: {len(old)} rows vs {len(units)}")
        return 1
    bad = failures(units, read(RULES))
    for line in bad:
        print(line)
    print(f"{len(units)} value units; {len(bad)} failures")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
