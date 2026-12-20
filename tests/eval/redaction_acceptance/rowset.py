"""The acceptance rows: schema, loading and the characters a row's labels name.

A row is one JSON object per line in ``rows/<tier>.jsonl``:

- ``id`` (unique across every tier), ``tier``, ``consumer`` (``grammar`` or
  ``C1``..``C7``), ``kind``, ``text``;
- ``secrets`` / ``clear``: ``[start, end)`` spans of ``text``. Every secret
  character must be covered and every clear character left visible, the
  truth as labelled, not what any engine does today;
- ``tag``: ``null``; ``{"ruling": "R<n>", "alt": {"secrets": .., "clear": ..}}``
  when the label depends on an owner ruling (the row holds the label under
  the recommended ruling, ``alt`` the other reading); or
  ``{"limit": "<name>"}``, a named limit: a failing row kept, listed, never
  fitted;
- ``issue``, ``part``, ``origin``, ``note`` and, on consumer and review rows,
  ``expect``, ``existing_test``, ``pr``, ``finding``, ``severity``,
  ``mechanism``.

The committed tiers are ``issue``, ``review``, ``corpus`` and ``blind``. The
``stored``, ``turn`` and ``planted`` tiers are built from real stored pastes
by ``local_tiers.py`` into a directory outside the repository and are never
committed (D5).
"""

from __future__ import annotations

import json
import pathlib
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator

ROWS_DIR = pathlib.Path(__file__).resolve().parent / "rows"
#: The repository root, which ``existing_test`` paths are relative to.
REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
COMMITTED_TIERS = ("issue", "review", "corpus", "blind")
LOCAL_TIERS = ("stored", "turn", "planted")
#: Built on load, never stored: ``large.py``'s texts.
GENERATED_TIERS = ("large",)
CONSUMERS = ("grammar", "C1", "C2", "C3", "C4", "C5", "C6", "C7")
#: Characters never counted when a label is checked: a quote or blank at a
#: value's edge belongs to the syntax around it, not to the value.
NOT_COUNTED = frozenset(" \t\r\n'\"")
#: Kinds scored as a property of the row's text, not by its labels alone.
STRUCTURE_KINDS = frozenset({"structure"})


@dataclass
class Row:
    id: str
    tier: str
    consumer: str
    kind: str
    text: str
    secrets: list[list[int]]
    clear: list[list[int]]
    tag: dict[str, Any] | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def ruling(self) -> str | None:
        return (self.tag or {}).get("ruling")

    @property
    def limit(self) -> str | None:
        return (self.tag or {}).get("limit")

    @property
    def held_out(self) -> bool:
        """A row tagged with a ruling or a limit is scored and listed, but no
        floor counts it until the owner rules (D8)."""
        return self.tag is not None

    def chars(self, which: str, *, quotes: bool = False) -> set[int]:
        """The counted character offsets of ``secrets`` or ``clear``."""
        out: set[int] = set()
        for start, end in getattr(self, which):
            for k in range(start, end):
                ch = self.text[k]
                if ch.isspace() or (not quotes and ch in NOT_COUNTED):
                    continue
                out.add(k)
        return out

    def to_json(self) -> dict[str, Any]:
        base = dict(
            id=self.id,
            tier=self.tier,
            consumer=self.consumer,
            kind=self.kind,
            text=self.text,
            secrets=self.secrets,
            clear=self.clear,
            tag=self.tag,
        )
        base.update(self.extra)
        return base


def _row(obj: dict[str, Any]) -> Row:
    core = ("id", "tier", "consumer", "kind", "text", "secrets", "clear", "tag")
    return Row(
        **{k: obj.get(k) for k in core},
        extra={k: v for k, v in obj.items() if k not in core},
    )


def read(path: pathlib.Path) -> Iterator[Row]:
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                yield _row(json.loads(line))


def load(
    tiers: Iterable[str] = COMMITTED_TIERS, local_dir: pathlib.Path | None = None
) -> list[Row]:
    """Rows of the named tiers; a local tier is read from ``local_dir``."""
    rows: list[Row] = []
    for tier in tiers:
        if tier in GENERATED_TIERS:
            from tests.eval.redaction_acceptance import large

            rows.extend(large.rows())
        elif tier in LOCAL_TIERS:
            if local_dir is None:
                raise ValueError(f"tier {tier!r} is local: pass local_dir")
            path = local_dir / f"{tier}.jsonl"
            if path.exists():
                rows.extend(read(path))
        else:
            for path in tier_paths(ROWS_DIR, tier):
                rows.extend(read(path))
            if (
                local_dir is not None
                and (local_dir / "held" / f"{tier}.jsonl").exists()
            ):
                rows.extend(read(local_dir / "held" / f"{tier}.jsonl"))
    return rows


#: Rows of a committed tier that GitHub push protection would refuse: their
#: synthetic values take a live provider's format. They stay in the local
#: directory (``held/{tier}.jsonl``) until each value is bypassed on the
#: owner's word; this file lists them by id, one ``tier id`` pair a line.
HELD_LIST = ROWS_DIR / "held_local.txt"


def incomplete(rows: list[Row], tiers: Iterable[str]) -> list[str]:
    """Why these rows are not the whole of the requested tiers: a tier that
    loaded nothing, or held-local rows not loaded (no ``--local``). Every
    judge refuses a verdict on an incomplete set."""
    tiers = tuple(tiers)
    present = {r.tier for r in rows}
    loaded = {r.id for r in rows}
    out = [f"tier {t!r} loaded no rows" for t in tiers if t not in present]
    for tier, ids in held_ids().items():
        if tier in tiers and not ids <= loaded:
            out.append(f"tier {tier!r}: {len(ids - loaded)} held-local rows not loaded")
    return out


def held_ids() -> dict[str, set[str]]:
    """The committed tiers' held-local row ids, by tier."""
    out: dict[str, set[str]] = {}
    if HELD_LIST.exists():
        for line in HELD_LIST.read_text().splitlines():
            if line.strip() and not line.startswith("#"):
                tier, row_id = line.split(maxsplit=1)
                out.setdefault(tier, set()).add(row_id)
    return out


#: A committed tier is split into files of at most this size: the repository
#: refuses a file over 1000 KB (``check-added-large-files``).
SHARD_BYTES = 800 * 1024


def tier_paths(directory: pathlib.Path, tier: str) -> list[pathlib.Path]:
    """A tier's files: ``{tier}.jsonl``, or its shards ``{tier}.N.jsonl`` in order."""
    whole = directory / f"{tier}.jsonl"
    if whole.exists():
        return [whole]
    shards = directory.glob(f"{tier}.*.jsonl")
    return sorted(shards, key=lambda p: int(p.name.split(".")[1]))


def write_tier(
    directory: pathlib.Path, tier: str, rows: Iterable[Row]
) -> list[pathlib.Path]:
    """Write a tier as one file, or as shards when it is over ``SHARD_BYTES``;
    the tier's old files are replaced."""
    lines = [json.dumps(r.to_json(), ensure_ascii=False) + "\n" for r in rows]
    for old in [directory / f"{tier}.jsonl", *directory.glob(f"{tier}.*.jsonl")]:
        old.unlink(missing_ok=True)
    chunks: list[list[str]] = [[]]
    size = 0
    for line in lines:
        n = len(line.encode("utf-8"))
        if chunks[-1] and size + n > SHARD_BYTES:
            chunks.append([])
            size = 0
        chunks[-1].append(line)
        size += n
    names = (
        [f"{tier}.jsonl"]
        if len(chunks) == 1
        else [f"{tier}.{i}.jsonl" for i in range(1, len(chunks) + 1)]
    )
    for name, chunk in zip(names, chunks):
        (directory / name).write_text("".join(chunk), encoding="utf-8")
    return [directory / n for n in names]


def write(path: pathlib.Path, rows: Iterable[Row]) -> None:
    """One row per line."""
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row.to_json(), ensure_ascii=False))
            fh.write("\n")


def validate(rows: Iterable[Row]) -> list[str]:
    """Structural errors in a row set; empty when the set is well formed."""
    errors: list[str] = []
    seen: set[str] = set()
    for r in rows:
        where = f"{r.tier}:{r.id}"
        if r.id in seen:
            errors.append(f"{where}: duplicate id")
        seen.add(r.id)
        if r.consumer not in CONSUMERS:
            errors.append(f"{where}: consumer {r.consumer!r}")
        if not isinstance(r.text, str):
            errors.append(f"{where}: text is not a string")
            continue
        for which in ("secrets", "clear"):
            for span in getattr(r, which):
                if not (
                    isinstance(span, list)
                    and len(span) == 2
                    and 0 <= span[0] < span[1] <= len(r.text)
                ):
                    errors.append(f"{where}: {which} span {span} out of bounds")
        if r.chars("secrets", quotes=True) & r.chars("clear", quotes=True):
            errors.append(f"{where}: a character is both secret and clear")
        if r.tag is not None:
            if set(r.tag) - {"ruling", "alt", "limit", "why"}:
                errors.append(f"{where}: tag keys {sorted(r.tag)}")
            if not (r.tag.get("ruling") or r.tag.get("limit")):
                errors.append(f"{where}: tag names no ruling or limit")
    return errors
