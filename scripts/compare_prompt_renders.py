#!/usr/bin/env python3
"""Write every fixed prompt text as two commits render it, and how they differ.

    python scripts/compare_prompt_renders.py BASE HEAD OUT_DIR

OUT_DIR gets ``base/`` and ``head/``, one file for each text (prompt variants, tool
messages, schemas and tool definitions), and ``summary.md``: the tokens of each text
on both sides, and each changed passage once with the texts that carry it. The texts
are those of ``prompt_variants.py`` (tests/unit/core/investigation/prompts) at each
commit; a commit older than that file is rendered with this checkout's copy.
"""

import argparse
import collections
import difflib
import io
import os
import pathlib
import re
import subprocess
import sys
import tarfile
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
VARIANTS = "tests/unit/core/investigation/prompts/prompt_variants.py"
sys.path.insert(0, str(ROOT))

from faultmaven.utils.token_estimation import estimate_tokens  # noqa: E402
from tests import offline_tiktoken  # noqa: E402


def render(commit: str, out: pathlib.Path) -> dict[str, str]:
    """The texts of *commit*, by file name, also written to *out*."""
    out.mkdir(parents=True, exist_ok=False)
    archive = subprocess.run(
        ["git", "-C", ROOT, "archive", commit], check=True, capture_output=True
    ).stdout
    with tempfile.TemporaryDirectory() as tree:
        tarfile.open(fileobj=io.BytesIO(archive)).extractall(tree, filter="data")
        copy = pathlib.Path(tree, VARIANTS)
        if not copy.exists():
            copy.write_text((ROOT / VARIANTS).read_text())
        module = VARIANTS.removesuffix(".py").replace("/", ".")
        subprocess.run(
            [sys.executable, "-m", module, str(out.resolve())],
            check=True,
            cwd=tree,
            env={**os.environ, "PYTHONPATH": tree},
            stderr=subprocess.DEVNULL,
        )
    return {path.stem: path.read_text() for path in sorted(out.iterdir())}


def changes(old: str, new: str):
    """Each changed passage as (words before, words after); line breaks do not count."""
    a, b = (re.findall(r"\S+", text) for text in (old, new))
    for tag, i, j, k, m in difflib.SequenceMatcher(None, a, b, False).get_opcodes():
        if tag != "equal":
            yield " ".join(a[i:j]), " ".join(b[k:m])


def summary(base: dict[str, str], head: dict[str, str]) -> str:
    def count(text: str) -> int:
        return estimate_tokens(text, provider="openai", model="gpt-4")

    lines = ["| Text | Before | After | Change |", "|---|---|---|---|"]
    passages = collections.defaultdict(list)
    for name in sorted(base.keys() | head.keys()):
        old, new = base.get(name, ""), head.get(name, "")
        if old != new:
            before, after = count(old), count(new)
            lines.append(f"| {name} | {before} | {after} | {after - before:+} |")
            for change in changes(old, new):
                passages[change].append(name)
    same = sum(base.get(name) == text for name, text in head.items())
    lines += ["", f"{same} of {len(head)} texts are the same.", ""]
    for (old, new), names in passages.items():
        lines += [
            f"- in {len(names)}: {', '.join(names)}",
            f"  - was: {old or '(nothing)'}",
        ]
        lines += [f"  - now: {new or '(nothing)'}"]
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    for name in ("base", "head", "out"):
        parser.add_argument(name)
    args = parser.parse_args()
    offline_tiktoken.install()
    out = pathlib.Path(args.out)
    text = summary(render(args.base, out / "base"), render(args.head, out / "head"))
    (out / "summary.md").write_text(text)
    print(out / "summary.md")


if __name__ == "__main__":
    main()
