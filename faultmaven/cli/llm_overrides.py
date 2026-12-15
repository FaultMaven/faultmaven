"""List or remove the LLM settings stored from the dashboard.

Under cloud, the values a platform admin saves are ``config_overrides`` rows
that outrank the environment. A start judges the result, so a stored value that
its gates refuse stops every pod, the dashboard that could change it included,
and editing the environment does not help (#3434). This command is the way back:
it needs the database, not a running API.

Usage (``fm-llm-overrides``, installed with the package)
---------------------------------------------------------
    fm-llm-overrides --show
    fm-llm-overrides --reset chat_provider --dry-run
    fm-llm-overrides --reset primary_provider fireworks_model --yes

A removed setting returns to its environment value. Rows under a key #3436
retired (``primary_provider``, ``<provider>_model``, ``local_model``) apply to
nothing; ``--show`` lists them and ``--reset`` removes them. Running replicas reload
within seconds; a pod that is refusing to start reads the change on its next
attempt. API keys are listed as ``set``, never printed.

Exit codes
----------
| 0 | success, a dry run, or ``--show`` |
| 1 | refused, nothing removed: a named key is not stored, the stored
      configuration works and what remains would not, or no ``--yes`` |
| 2 | argparse usage error |
| 3 | removed, but Redis did not answer: restart the running replicas |
"""

from __future__ import annotations

# First: the process outputs go through the log chain from here on (#2888).
from faultmaven.cli import _log_chain  # isort: skip

import argparse
import sys

from faultmaven.cli._confirmation import require_confirmation
from faultmaven.cli._container import run_command
from faultmaven.cli._database_gate import require_persistent_database_or_exit
from faultmaven.config.tls_root_set import apply_root_set

#: argparse's ``description``: a literal, as ``python -OO`` strips ``__doc__``.
_SUMMARY = (
    "List or remove the LLM settings stored from the dashboard, which outrank "
    "the environment."
)


async def llm_overrides(*, reset: list[str] | None, dry_run: bool) -> int:
    """List the stored overrides, or remove ``reset``. Returns the exit code."""
    from faultmaven.config.llm_config_overrides import (
        reset_closure,
        reset_overrides,
        retired_stored_keys,
        startup_refusal,
    )
    from faultmaven.infrastructure.persistence.llm_config_repository import (
        get_all_overrides,
    )

    stored = await get_all_overrides()
    retired = retired_stored_keys(stored)
    print(f"Stored LLM overrides: {len(stored)}")
    for key in sorted(stored):
        value = "set" if key.endswith("_api_key") else stored[key]
        note = "  (retired, applies to nothing)" if key in retired else ""
        print(f"  {key} = {value}{note}")
    if reset is None:
        refusal = startup_refusal(stored)
        if refusal is not None:
            print(f"\n⚠️  A start refuses this configuration: {refusal}")
        return 0

    missing = sorted(set(reset) - set(stored))
    if missing:
        print(f"\n❌ Not stored: {', '.join(missing)}. Nothing was removed.")
        return 1
    keys = reset_closure(reset, stored)
    refusal = startup_refusal({k: v for k, v in stored.items() if k not in keys})
    if refusal is not None:
        if startup_refusal(stored) is None:
            # Running replicas reload what remains within seconds, ungated.
            print(
                "\n❌ The stored configuration works, and without "
                f"{', '.join(keys)} it would not: {refusal}\n"
                "   Nothing was removed. Running replicas would switch to it at "
                "once. Remove the setting that needs it in the same command, or "
                "supply the missing value in the environment first."
            )
            return 1
        print(f"\n⚠️  What remains is still refused at startup: {refusal}")
    if dry_run:
        print(f"\nDry run: would remove {', '.join(keys)}. Re-run with --yes.")
        return 0
    told = await reset_overrides(keys)
    print(f"\n✅ Removed {', '.join(keys)}: the environment's values apply again.")
    if not told:
        print(
            "❌ Redis did not answer, so running replicas were not told to "
            "reload. Restart them: each keeps the old values until then."
        )
        return 3
    return 0


def main() -> None:
    """Console entrypoint (``fm-llm-overrides``)."""
    _log_chain.install_command_logging()
    apply_root_set()
    parser = argparse.ArgumentParser(prog="fm-llm-overrides", description=_SUMMARY)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--show", action="store_true", help="List the stored overrides; write nothing"
    )
    mode.add_argument(
        "--reset",
        nargs="+",
        metavar="KEY",
        help="Remove these overrides, so the environment's values apply again",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be removed and exit without writing",
    )
    parser.add_argument(
        "--yes", action="store_true", help="Confirm the removal (required for --reset)"
    )
    args = parser.parse_args()
    if not args.show:
        require_confirmation(
            parser, args, "This changes the LLM configuration of every replica."
        )

    require_persistent_database_or_exit()

    sys.exit(run_command(llm_overrides(reset=args.reset, dry_run=args.dry_run)))


if __name__ == "__main__":
    main()
