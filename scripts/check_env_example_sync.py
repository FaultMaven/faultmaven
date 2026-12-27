#!/usr/bin/env python3
"""Guard: .env.example must stay in sync with settings.py defaults, and the
documents must name only settings the code reads.

Standalone config contract (agreed design):
  - settings.py Field(default=...) is the RUNTIME source of truth.
  - .env.example is its human-facing MIRROR: every variable it documents (as
    `KEY=value` or a commented `# KEY=value`) must show the SAME default.
  - No line names an LLM variable #3436 retired (startup refuses them).
  - The CHAT model block shows each provider's model spec default
    (faultmaven/config/llm_model_spec.toml) as "<provider> <model>".
  - This check fails CI / the commit on any divergence, so a default can be
    re-defined in one place without silent drift.

Scope (what is value-checked):
  - Scalar defaults only: str / int / float / bool / Enum.
  - SKIPPED (no shippable scalar default, so not value-checked):
      * secrets (SecretStr)         — user-provided or auto-generated, shown blank
      * fields whose default is None — optional, shown blank/commented
      * complex defaults (list/dict) and default_factory fields
  - Variables in .env.example that are NOT settings fields must be in ALLOWLIST
    (e.g. compose-only knobs); otherwise they're flagged as unknown (typo guard).

The documents (#3583): the Markdown files DOCUMENT_GLOBS lists, outside any
archive/ or working/ directory. Only names are checked, not values. A name is read from
  - a fenced sample: ``NAME=``, and ``NAME:`` at the start of a line of a YAML
    one. Names with an underscore only: PORT= is not told from a shell variable;
  - a settings table (its first header cell says variable, setting, flag or
    env): each backticked upper-case name in the first column.
Each must be a settings field, or in ALLOWLIST or DOCUMENT_ALLOWLIST.

Usage:  python scripts/check_env_example_sync.py        # exit 1 on drift
"""

from __future__ import annotations

import enum
import inspect
import re
import sys
from pathlib import Path

from pydantic_settings import BaseSettings

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import faultmaven.config.settings as settings_module  # noqa: E402

# Variables that legitimately appear in .env.example but are not pydantic
# settings fields (consumed elsewhere, e.g. by docker compose, or read directly
# via os.getenv by a dependency-free module).
ALLOWLIST = {
    "FM_IMAGE_TAG",
    # Read via os.environ in config/tls_root_set.py, which runs before any
    # settings exist, in every launcher and entrypoint (#2692).
    "TLS_EXTRA_CA_FILE",
    "FM_DASHBOARD_IMAGE_TAG",
    # Read via os.getenv in infrastructure/llm/pricing.py, which is kept free of
    # the settings import so it stays trivially unit-testable and hot-path-safe.
    "LLM_PRICING_OVERRIDES",
    # Owned by the Opik SDK, not by settings.py: OpikConfig reads it from
    # os.environ (env_prefix="opik_") and main.py's load_settings_dotenv() puts
    # .env there first. Mirroring it as a settings field would shadow the SDK's default.
    "OPIK_TRACK_DISABLE",
    # Owned by the Opik SDK the same way, read when it is imported;
    # infrastructure/observability/opik_sdk.py defaults it to false first.
    "OPIK_SENTRY_ENABLE",
    # Read via os.getenv in config/protection.py
    # (``resolve_protection_profile``), the one reader that decides which
    # protection preset a deployment installs. Not mirrored as a settings
    # field for the same reason as the two below — it populates
    # ProtectionSettings, a plain BaseModel — and additionally because a
    # settings field would invite a second reader: the whole point of the key
    # is that nothing can disagree about whether the bypass headers are armed.
    "PROTECTION_PROFILE",
    # Read via os.getenv in config/protection.py (``_fail_open_default``), which
    # builds ProtectionSettings — a plain BaseModel, not a BaseSettings section.
    # Deliberately NOT mirrored as a settings field: the adjacent
    # settings.protection.fail_open (PROTECTION_FAIL_OPEN) governs PII redaction
    # and has the opposite default, and two similarly-named fields on the
    # same section is exactly the one-key-two-meanings confusion this key exists
    # to remove.
    "PROTECTION_RATE_LIMIT_FAIL_OPEN",
    # Read via os.getenv in config/protection.py (``get_trusted_proxies``),
    # for the same reason as the key above: it populates ProtectionSettings,
    # which is a plain BaseModel rather than a BaseSettings section. Mirroring
    # it onto settings would give the trust policy a second source, and the
    # whole point of the key is that all of its consumers cannot disagree about
    # which proxies a deployment believes. In full: both presets in
    # config/protection.py, PerformanceTrackingMiddleware
    # (api/middleware/performance.py), the OAuth/SSO limiter
    # (modules/auth/api/rate_limiting.py) and the logging middleware
    # (api/middleware/logging.py).
    "PROTECTION_TRUSTED_PROXIES",
}

# Names a document's sample or settings table may show that are neither a
# settings field nor in ALLOWLIST.
DOCUMENT_ALLOWLIST = {
    # Read from the environment by the code, before or outside the settings.
    "CONFIG_PRESET",  # config/presets.py
    "ENABLE_METRICS",  # infrastructure/shims/metrics.py
    # Read by this repository's test setup.
    "FM_BENCHMARK_ABSOLUTE",  # tests/wallclock/calibration.py
    "FM_COVERAGE_CONCURRENCY",  # pyproject.toml, [tool.coverage.run]
    "FM_TEST_ALLOW_LIVE_NETWORK",  # tests/network_guard.py
    # Read by scripts/refactor/ (poison_plugin.py, train_step.sh).
    "POISON_KIND",
    "POISON_TARGET",
    "TRAIN_BASE",
    "TRAIN_MODULE_MAP",
    # Read by another program the sample runs.
    "OLLAMA_HOST",  # Ollama
    "OPENSSL_FIPS",  # the bitnami/postgresql image
    "POSTGRES_DB",  # the PostgreSQL images, as the next two
    "POSTGRES_PASSWORD",
    "POSTGRES_USER",
    "VITE_API_URL",  # faultmaven-dashboard
    # Shell variables a sample sets and then uses.
    "BACKUP_DIR",
    "OWNER_DSN",
    # The setting a guide tells its reader to add.
    "MY_TOOL_API_KEY",
    "MY_TOOL_ENDPOINT",
    "MY_TOOL_TIMEOUT",
    "TOGETHER_API_KEY",
}

DOCUMENT_GLOBS = ("*.md", "docs/**/*.md", ".claude/rules/*.md", "faultmaven/**/*.md")

# Not checked. The owner's ruling on #1335 (2026-11-16) corrects the monitoring
# runbook's procedures only; whether the dead settings go from these two is the
# owner's to answer (#3583). An entry whose file names none fails the check.
EXCEPTED_DOCUMENTS = (
    "docs/operations/monitoring/configuration.md",
    "docs/operations/monitoring/implementation-guide.md",
)

_NAME = r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+"
FENCE_RE = re.compile(r"[\s>]*(`{3,}|~{3,})\s*(\S*)")
SAMPLE_RE = re.compile(rf"(?<![\w$*./?&{{-])({_NAME})=(?!=)")
YAML_RE = re.compile(rf"\s*(?:#\s*)?({_NAME}):(?:\s|$)")
TABLE_RULE_RE = re.compile(r"[\s>]*\|?(?:\s*:?-+:?\s*\|)+(?:\s*:?-+:?)?\s*")
SETTINGS_HEADER_RE = re.compile(r"\b(?:variable|setting|flag|env)s?\b", re.I)
CELL_NAME_RE = re.compile(r"`([A-Z][A-Z0-9_]+)(?:=[^`]*)?`")

# Capture optional leading "#": commented lines document the DEFAULT (checked
# against settings.py); active lines are user overrides/placeholders (not checked).
ASSIGN_RE = re.compile(r"^\s*(#\s*)?([A-Z][A-Z0-9_]+)\s*=\s*(.*?)\s*$")


def collect_settings_defaults() -> dict[str, dict]:
    """env-name -> {default, is_secret, is_complex, has_factory}."""
    out: dict[str, dict] = {}
    for _, obj in vars(settings_module).items():
        if not (inspect.isclass(obj) and issubclass(obj, BaseSettings)):
            continue
        if obj is BaseSettings:
            continue
        for fname, field in obj.model_fields.items():
            env = field.validation_alias
            if not isinstance(env, str):
                env = (obj.model_config.get("env_prefix", "") + fname).upper()
            is_secret = "SecretStr" in str(field.annotation)
            has_factory = field.default_factory is not None
            default = None if has_factory else field.default
            is_complex = isinstance(default, (list, dict, tuple, set))
            # First definition wins; sub-settings env names are unique in practice.
            out.setdefault(
                env,
                {
                    "default": default,
                    "is_secret": is_secret,
                    "is_complex": is_complex,
                    "has_factory": has_factory,
                },
            )
    return out


def normalize(value) -> str:
    if isinstance(value, enum.Enum):
        return str(value.value)
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def parse_env_example(path: Path) -> list[tuple[int, str, str]]:
    """Return [(lineno, KEY, value)] for every COMMENTED assignment.

    Only commented `# KEY=value` lines are the documented defaults that must
    mirror settings.py. Active (uncommented) lines are user overrides/placeholders
    and are intentionally not value-checked.
    """
    rows = []
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        m = ASSIGN_RE.match(line)
        if m and m.group(1):  # group(1) present == commented
            # Strip a trailing inline comment. The `\s+#` (whitespace REQUIRED
            # before #) intentionally matches python-dotenv semantics: a `#` with
            # no preceding space is part of the value (e.g. KEY=a#b -> "a#b"), so
            # we must NOT strip it — that keeps this check consistent with how the
            # value is actually parsed at runtime.
            value = re.sub(r"\s+#.*$", "", m.group(3))
            rows.append((i, m.group(2), value))
    return rows


def run_checks(
    env_example_path: Path = ROOT / ".env.example",
) -> tuple[list[str], int, int, list[str]]:
    """Run all sync checks; return (errors, scalar_checked, defaults_shown, skipped)."""
    defaults = collect_settings_defaults()
    rows = parse_env_example(env_example_path)

    errors: list[str] = []
    skipped: list[str] = []
    checked = 0
    seen: dict[str, str] = {}

    for lineno, key, val in rows:
        if key in seen and seen[key] != val:
            errors.append(
                f"L{lineno}: {key} documented twice with different values "
                f"({seen[key]!r} vs {val!r}) — show one canonical default"
            )
        seen[key] = val

        if key in ALLOWLIST:
            continue
        if key not in defaults:
            errors.append(
                f"L{lineno}: {key} is in .env.example but is not a settings field "
                f"(typo? or add to ALLOWLIST in this script if intentional)"
            )
            continue

        info = defaults[key]
        if (
            info["is_secret"]
            or info["has_factory"]
            or info["is_complex"]
            or info["default"] is None
        ):
            skipped.append(f"{key} (no shippable scalar default)")
            continue

        expected = normalize(info["default"])
        if val != expected:
            errors.append(
                f"L{lineno}: {key} drift — .env.example={val!r} but "
                f"settings.py default={expected!r}"
            )
        else:
            checked += 1

    # Third leg: no line names a variable #3436 retired; startup refuses
    # each one, through the same function (R9).
    from faultmaven.config.retired_llm_variables import retired_llm_variables

    retired = retired_llm_variables({key: "x" for key in seen})
    errors.extend(f"{key} is retired: use {fix}" for key, fix in retired)

    # Fourth leg: the CHAT model block names each provider's default model as
    # the model spec file has it (#3435), as "<provider> <model>".
    from faultmaven.config.llm_model_spec import load_model_spec

    prose = " ".join(
        line.lstrip("#").strip()
        for line in env_example_path.read_text().splitlines()
        if line.startswith("#")
    )
    defaults_shown = 0
    for name, provider in load_model_spec().providers.items():
        if not provider.default_model:
            continue
        if f"{name} {provider.default_model}" in " ".join(prose.split()):
            defaults_shown += 1
        else:
            errors.append(
                f"the CHAT model block does not show {name}'s spec default "
                f"{provider.default_model!r} as '{name} {provider.default_model}'"
            )

    return errors, checked, defaults_shown, skipped


def names_in_document(text: str) -> list[tuple[int, str]]:
    """Return [(lineno, NAME)] for each name a sample or a settings table shows."""
    found: list[tuple[int, str]] = []
    fence, info, first_cell, in_settings_table = "", "", "", False
    for lineno, line in enumerate(text.splitlines(), 1):
        mark = FENCE_RE.match(line)
        names: list[str] = []
        if fence:
            if mark and mark[1].startswith(fence) and not mark[2]:
                fence = ""
                continue
            names = SAMPLE_RE.findall(line)
            if info in ("yaml", "yml"):
                names += YAML_RE.findall(line)
        elif mark:
            fence, info, in_settings_table = mark[1], mark[2].lower(), False
        elif TABLE_RULE_RE.fullmatch(line):
            in_settings_table = bool(SETTINGS_HEADER_RE.search(first_cell))
        else:
            first_cell = line.strip(" >").removeprefix("|").split("|")[0]
            in_settings_table = in_settings_table and "|" in line
            if in_settings_table:
                names = CELL_NAME_RE.findall(first_cell)
        found.extend((lineno, name) for name in names)
    return found


def check_documents(
    root: Path = ROOT, excepted: tuple[str, ...] = EXCEPTED_DOCUMENTS
) -> tuple[list[str], int]:
    """Return (errors, names seen) for the documents under ``root``."""
    known = {*collect_settings_defaults(), *ALLOWLIST, *DOCUMENT_ALLOWLIST}
    errors: list[str] = []
    seen: set[str] = set()
    still_needed: set[str] = set()
    for path in sorted({p for glob in DOCUMENT_GLOBS for p in root.glob(glob)}):
        relative = path.relative_to(root)
        if {"archive", "working", "CHANGELOG.md"} & set(relative.parts):
            continue
        for lineno, name in names_in_document(path.read_text(encoding="utf-8")):
            seen.add(name)
            if name in known:
                continue
            if relative.as_posix() in excepted:
                still_needed.add(relative.as_posix())
            else:
                errors.append(f"{relative}:{lineno}: {name} is not a setting")
    errors.extend(
        f"{name} names no unknown setting: remove it from EXCEPTED_DOCUMENTS"
        for name in excepted
        if name not in still_needed
    )
    return errors, len(seen)


def main() -> int:
    document_errors, names_seen = check_documents()
    print(f"documents: {names_seen} name(s), {len(document_errors)} problem(s)")
    for e in document_errors:
        print(f"  ✗ {e}")
    if document_errors:
        print(
            "\nFix: name the setting that does it, or delete the statement; a name "
            "something else reads goes in DOCUMENT_ALLOWLIST.\n"
        )

    errors, checked, defaults_shown, skipped = run_checks()
    print(
        f"checked {checked} scalar default(s) + {defaults_shown} model spec "
        f"default(s); "
        f"skipped {len(skipped)} (secret/None/complex); {len(errors)} problem(s)"
    )
    if errors:
        print("\n.env.example is OUT OF SYNC with settings.py:\n")
        for e in errors:
            print(f"  ✗ {e}")
        print(
            "\nFix: update the value in .env.example to match settings.py "
            "(or update the settings.py default if the default itself should change)."
        )
        return 1
    print("✓ .env.example matches settings.py for every documented scalar default")
    return 1 if document_errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
