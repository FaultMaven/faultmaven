"""Undo the archiving of one case (#3576) until it is trimmed, with the API's settings
and its database role. The case is live again as it was, and its 90 days begin again.

Exit codes
----------
| 0 | undone, or it was not archived: an archive that is kept is named; or a dry run |
| 1 | refused or failed: nothing was changed unless it says so, as where the case was
      undone and every archive kept, as it differs. Where it says that archives may be
      left in storage, run it again |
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

#: argparse's texts. Literals: ``python -OO`` strips docstrings.
_SUMMARY = "Make an archived case a live case again, as long as it is not trimmed."
_NOT_BROUGHT_BACK = (
    "Not brought back: a driver's release, an unshare and a reassignment made while "
    "the case was archived, and the notice in the case of a runbook conversion that "
    "ended then."
)


async def undo_case_archiving(args: argparse.Namespace) -> int:
    """Look, or undo. Returns the process exit code."""
    from faultmaven.cli._tenant import EnterpriseRefused, bind_and_load_enterprise
    from faultmaven.container import container
    from faultmaven.modules.case.contracts import ArchivingStopped

    if await compose() is None:
        return 1
    try:
        await bind_and_load_enterprise(args.enterprise_id)
        undo = container.get_case_service().archiving_undo
        given = (args.case, args.enterprise_id, _actor())
        end = await undo.undo(*given, look=args.dry_run)
    except EnterpriseRefused as exc:
        print(f"❌ {refusal_text(exc)}", file=sys.stderr)
        return 1
    except ArchivingStopped as exc:
        then = "Look with --dry-run whether it was undone, and run this again."
        print(f"❌ {refusal_text(exc)}. {then}", file=sys.stderr)
        return 1
    what = "Dry run, nothing written. " if args.dry_run else ""
    print(f"{what}Case {args.case}: {end.kind}, {end.reason or 'it is in use'}")
    return 0 if end.kind in ("good", "undone", "cleared") else 1


def main() -> None:
    """Console entrypoint (``fm-undo-case-archiving``)."""
    _log_chain.install_command_logging()
    apply_root_set()
    parser = argparse.ArgumentParser(
        prog="fm-undo-case-archiving", description=_SUMMARY, epilog=_NOT_BROUGHT_BACK
    )
    parser.add_argument("--enterprise-id", required=True, metavar="ID")
    parser.add_argument("--case", required=True, metavar="ID")
    parser.add_argument("--dry-run", action="store_true", help="look, write nothing")
    parser.add_argument("--yes", action="store_true", help="confirm the write")
    args = parser.parse_args()
    require_confirmation(parser, args, "This makes the case a live case again.")
    require_persistent_database_or_exit()
    sys.exit(run_with_container(undo_case_archiving(args)))
