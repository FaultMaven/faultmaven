#!/usr/bin/env python3
"""Write every fixed prompt text as two commits render it, and how they differ.

    python scripts/compare_prompt_renders.py BASE HEAD OUT_DIR

OUT_DIR gets ``base/`` and ``head/``, one file for each text (prompt variants, tool
messages, schemas, tool definitions), and ``summary.md``: the tokens before and after,
and each changed passage once, with the texts that carry it. The texts are those of
tests/unit/core/investigation/prompts/prompt_variants.py at each commit; a commit
without that file is rendered with this checkout's copy.
"""

import difflib
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter, defaultdict

ROOT = pathlib.Path(__file__).resolve().parent.parent
VARIANTS = "tests/unit/core/investigation/prompts/prompt_variants.py"
sys.path.insert(0, str(ROOT))

from faultmaven.utils.token_estimation import estimate_tokens  # noqa: E402
from tests import offline_tiktoken  # noqa: E402


def render(commit: str, out: pathlib.Path) -> dict[str, str]:
    """The texts of *commit* by file name, also written to *out*."""
    out.mkdir(parents=True)
    git = ["git", "-C", str(ROOT), "archive", commit]
    archive = subprocess.run(git, check=True, capture_output=True).stdout
    with tempfile.TemporaryDirectory() as tree:
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(tree, filter="data")
        module = pathlib.Path(tree, VARIANTS)
        if not module.exists():
            module.write_text((ROOT / VARIANTS).read_text())
        run = [sys.executable, "-m", VARIANTS[:-3].replace("/", "."), out.resolve()]
        env = {**os.environ, "PYTHONPATH": tree}
        subprocess.run(run, check=True, cwd=tree, env=env, stderr=subprocess.DEVNULL)
    return {path.stem: path.read_text() for path in sorted(out.iterdir())}


def leaves(node, path=()) -> set:
    """Each value of a JSON document with the keys that lead to it."""
    if not isinstance(node, (dict, list)) or not node:
        return {(path, json.dumps(node))}
    items = node.items() if isinstance(node, dict) else enumerate(node)
    return set().union(*(leaves(value, (*path, key)) for key, value in items))


def changes(old: str, new: str):
    """Each changed passage, before and after; line breaks do not count. Of a JSON
    document: how many values went and came, by their key."""
    if old[:1] == new[:1] == "{":
        was, now = leaves(json.loads(old)), leaves(json.loads(new))
        for side in ((was - now, ()), ((), now - was)):
            for key, n in Counter(path[-1] for path, _ in side[0] or side[1]).items():
                yield (f"`{key}` ({n})", "") if side[0] else ("", f"`{key}` ({n})")
        return
    a, b = old.split(), new.split()
    for tag, i, j, k, m in difflib.SequenceMatcher(None, a, b, False).get_opcodes():
        if tag != "equal":
            yield " ".join(a[i:j]), " ".join(b[k:m])


def summary(base: dict[str, str], head: dict[str, str]) -> str:
    def tokens(texts) -> int:
        return sum(estimate_tokens(t, provider="openai", model="gpt-4") for t in texts)

    rows, passages = defaultdict(list), defaultdict(Counter)
    for name in sorted(base.keys() | head.keys()):
        pair = base.get(name, ""), head.get(name, "")
        if pair[0] != pair[1]:
            row = re.sub("__.*", "", name)
            rows[row].append(pair)
            for change in changes(*pair):
                passages[change][row] += 1
    lines = ["| Changed texts | Tokens before | After | Change |", "|---|---|---|---|"]
    for row, pairs in rows.items():
        was, now = map(tokens, zip(*pairs))
        lines.append(f"| {row} ({len(pairs)}) | {was} | {now} | {now - was:+} |")
    same = sum(base.get(name) == text for name, text in head.items())
    lines += ["", f"{same} of {len(head)} texts are the same.", ""]
    for (was, now), carried in passages.items():
        where = ", ".join(f"{row} ({n})" for row, n in carried.items())
        lines += [f"- was: {was or '-'}", f"  - now: {now or '-'}", f"  - in: {where}"]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    offline_tiktoken.install()
    target = pathlib.Path(sys.argv[3])
    sides = (render(c, target / s) for c, s in zip(sys.argv[1:3], ("base", "head")))
    (target / "summary.md").write_text(summary(*sides))
    print(target / "summary.md")
