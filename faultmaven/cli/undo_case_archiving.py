"""Undo the archiving of one case (#3576), as long as it is not trimmed, with the API's
settings and its database role. The case is a live case again, and its 90 days begin
again. Its archives stay in storage until the case is deleted, and nobody is served one.

Exit codes
----------
| 0 | undone; or the case is not archived, and nothing was changed; or a dry run |
| 1 | not undone, and nothing was changed: refused, as for a case that is trimmed, being
      deleted or not found; in use; or an error. Or the database did not say whether it
      was undone: run it again. Or neither ``--dry-run`` nor ``--yes`` was given |
| 2 | argparse usage error |
"""

from __future__ import annotations

# First: the process outputs go through the log chain from here on (#2888).
from faultmaven.cli import _log_chain  # isort: skip

import argparse
import sys

from faultmaven.cli._confirmation import require_confirmation
from faultmaven.cli._container import run_with_container
from faultmaven.cli._database_gate import require_persistent_database_or_exit
from faultmaven.cli._refusal import refusal_text
from faultmaven.cli.archive_cases import compose
from faultmaven.cli.reassign_cases import _actor
from faultmaven.config.tls_root_set import apply_root_set

#: argparse's ``description``. A literal: ``python -OO`` strips docstrings.
_SUMMARY = "Make an archived case a live case again, as long as it is not trimmed."


async def undo_case_archiving(args: argparse.Namespace) -> int:
    """Look, or undo. Returns the process exit code."""
    from faultmaven.cli._tenant import EnterpriseRefused, bind_and_load_enterprise
    from faultmaven.container import container

    if await compose() is None:
        return 1
    try:
        await bind_and_load_enterprise(args.enterprise_id)
    except EnterpriseRefused as exc:
        print(f"❌ {refusal_text(exc)}", file=sys.stderr)
        return 1
    undo, case = container.get_case_service().archiving_undo, args.case
    if args.dry_run:
        end = await undo.look(case, args.enterprise_id)
    else:
        end = await undo.undo(case, args.enterprise_id, _actor())
    dry = "Dry run, nothing written. " if args.dry_run else ""
    print(f"{dry}Case {case}: {end.kind}, {end.reason}")
    return 0 if end.kind in ("undone", "undoable", "live") else 1


def main() -> None:
    """Console entrypoint (``fm-undo-case-archiving``)."""
    _log_chain.install_command_logging()
    apply_root_set()
    parser = argparse.ArgumentParser(
        prog="fm-undo-case-archiving", description=_SUMMARY
    )
    parser.add_argument("--enterprise-id", required=True, metavar="ID")
    parser.add_argument("--case", required=True, metavar="ID")
    parser.add_argument("--dry-run", action="store_true", help="look, write nothing")
    parser.add_argument("--yes", action="store_true", help="confirm the write")
    args = parser.parse_args()
    require_confirmation(parser, args, "This makes the case a live case again.")
    require_persistent_database_or_exit()
    sys.exit(run_with_container(undo_case_archiving(args)))
