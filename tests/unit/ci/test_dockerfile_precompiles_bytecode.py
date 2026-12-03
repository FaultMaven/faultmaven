"""The image ships bytecode for the standard library and the application code.

``PYTHONDONTWRITEBYTECODE`` is set, so nothing writes bytecode at runtime, and
the base image ships its standard library with none. Workers start as
``python -m`` from ``/app`` (``worker_process.py``), so they import
``/app/faultmaven``, not the copy pip compiled. Without these two build steps
every worker spawn recompiled what it imports (#3212). These tests pin:

- the standard library is compiled as root, before the runtime user is set,
  so that user only reads it;
- the application code is compiled after its source is copied, with no later
  copy over it, as the runtime user who owns the tree;
- both use ``unchecked-hash``, so a later change to the files' mtimes cannot
  turn the caches stale with nothing to rewrite them; the application step
  forces it (``-f``) over any cache the build context carried in.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
DOCKERFILE = REPO_ROOT / "Dockerfile"

UNCHECKED = "--invalidation-mode unchecked-hash"


def _instructions() -> list[str]:
    """The Dockerfile's instructions, continuation lines joined, comments out."""
    text = re.sub(r"\\\n", " ", DOCKERFILE.read_text(encoding="utf-8"))
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def _users() -> list[str]:
    """The user each instruction runs as: root until the first ``USER``."""
    user, users = "root", []
    for step in _instructions():
        if step.startswith("USER "):
            user = step.split(None, 1)[1].strip()
        users.append(user)
    return users


def _runtime_user() -> str:
    return _users()[-1]


def _compile_steps() -> dict[str, int]:
    """The index of each ``compileall`` RUN, by what it compiles."""
    steps = [
        (i, step)
        for i, step in enumerate(_instructions())
        if step.startswith("RUN ") and "compileall" in step
    ]
    found = {}
    for i, step in steps:
        if "sysconfig" in step and '["stdlib"]' in step:
            found.setdefault("stdlib", []).append(i)
        elif step.rstrip().endswith("/app/faultmaven"):
            found.setdefault("app", []).append(i)
    assert sorted(found) == ["app", "stdlib"] and all(
        len(v) == 1 for v in found.values()
    ), f"expected one stdlib and one app compileall step, found {steps}"
    assert len(steps) == 2, steps
    return {name: v[0] for name, v in found.items()}


def test_both_steps_use_unchecked_hash():
    steps = _instructions()
    for name, index in _compile_steps().items():
        assert UNCHECKED in steps[index], (name, steps[index])


def test_the_standard_library_is_compiled_as_root_before_the_runtime_user():
    index = _compile_steps()["stdlib"]
    users = _users()
    assert users[index] == "root", users[index]
    first_runtime = users.index(_runtime_user())
    assert index < first_runtime, (index, first_runtime)
    assert "-x '/site-packages/'" in _instructions()[index]


def test_the_application_code_is_compiled_after_its_copy_as_the_runtime_user():
    steps = _instructions()
    index = _compile_steps()["app"]
    copies = [
        i
        for i, step in enumerate(steps)
        if step.startswith("COPY ") and step.split()[-1].rstrip("/") == "./faultmaven"
    ]
    assert copies, "no COPY of the source into ./faultmaven"
    assert max(copies) < index, (copies, index)
    assert _users()[index] == _runtime_user() != "root"
    assert " -f " in steps[index], steps[index]
    owner = re.search(r"--chown=(\w+)", steps[max(copies)])
    assert owner and owner.group(1) == _runtime_user(), steps[max(copies)]
