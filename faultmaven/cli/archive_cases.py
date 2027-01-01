"""Remove what an undo left (#3576), archive the finished cases that are due, in every
enterprise, then check the archives in the time that is left.

For the hosted service (``DEPLOYMENT_MODE=cloud``), with the API's settings and its
database role: one run of ``faultmaven/infrastructure/tasks/archive_cases.py``.
Without ``CASE_ARCHIVING_START_DATE``, or before it, it archives nothing and counts
the cases whose 90 days have passed. The rest it does all the same.

One case is bounded only by the time limits of its database statements and of its
calls to storage and Redis. SIGTERM ends the run at once: its case is then as it was,
or archived.

Exit codes
----------
| 0 | the run ended; due or archived cases in use, or left by a limit, wait |
| 1 | refused (nothing done); ended early by a store's failure or SIGTERM; a case
      failed or was refused, as when an upload is not in storage; a finished case has
      no end time; an archive was not good, also when a new one was written, or was
      not checked for 7 days; what an undo left was not removed, also as the case
      was in use or the time had ended; and, unless it only
      counts, no enterprise was seen, or a case was left more than 14 days after it
      was due |
| 2 | argparse usage error |
"""

from __future__ import annotations

# First: the process outputs go through the log chain from here on (#2888).
from faultmaven.cli import _log_chain  # isort: skip

import argparse
import asyncio
import signal
import sys
from typing import Any, Optional

from faultmaven.cli._container import run_with_container
from faultmaven.cli._database_gate import require_persistent_database_or_exit
from faultmaven.cli._refusal import refusal_text
from faultmaven.config.tls_root_set import apply_root_set

#: argparse's ``description``. A literal: ``python -OO`` strips docstrings.
_SUMMARY = (
    "Archive the finished cases that are due, in every enterprise "
    "(DEPLOYMENT_MODE=cloud). Before CASE_ARCHIVING_START_DATE, or without one, "
    "archive nothing and count the cases whose 90 days have passed. Then check the "
    "archives there are, in the time that is left. What an undo left is removed first."
)


async def compose() -> Any:
    """Compose what archiving and its undo need: the settings, or None if refused."""
    from faultmaven.config.deployment_coherence import (
        DeploymentCoherenceError,
        validate_deployment_coherence,
    )
    from faultmaven.config.settings import get_settings
    from faultmaven.container import container
    from faultmaven.infrastructure.persistence.rls_role_guard import (
        assert_app_db_role_enforces_rls,
    )
    from faultmaven.providers.tenancy.factory import BUILTIN_MULTI, coerce_provider_name

    settings = get_settings()
    if not settings.is_cloud or settings.server.skip_service_checks:
        # Under the second, this process would not see the API's work on a case.
        why = "it needs DEPLOYMENT_MODE=cloud, without SKIP_SERVICE_CHECKS."
        print(f"❌ Refusing to run: {why}", file=sys.stderr)
        return None
    tenancy = coerce_provider_name(settings.providers.tenant_provider)
    try:
        validate_deployment_coherence(settings)
        await container.initialize()
        await assert_app_db_role_enforces_rls(is_multi_tenant=tenancy == BUILTIN_MULTI)
    except DeploymentCoherenceError as exc:
        print(f"❌ Refusing to run: {refusal_text(exc)}", file=sys.stderr)
        return None
    return settings


async def archive_cases(args: argparse.Namespace) -> int:
    """Run once. Returns the process exit code."""
    from faultmaven.container import container
    from faultmaven.infrastructure.tasks import archive_cases as task

    settings = await compose()
    if settings is None:
        return 1
    start = settings.case.archiving_start_date
    # A cancelled run lets its case go. By default the signal ends the process there.
    this_run = asyncio.current_task()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, this_run.cancel)
    try:
        run = await task.archive_cases(
            container.get_case_service().archiver,
            start,
            max_cases=args.limit,
            max_seconds=args.minutes * 60,
            only=args.case,
            accept_missing=args.accept_missing_uploads,
        )
    except asyncio.CancelledError:
        print("❌ The run was ended by a signal.", file=sys.stderr)
        return 1
    _print(run, start, args.case)
    return 1 if run.failed else 0


def _print(run: Any, start: Any, named: Optional[str]) -> None:
    """The run in counts, then by id each case that needs someone."""
    if run.stopped:
        print("Ended early: each count is of what the run had seen until then.")
    if run.counting:
        when = f"the first day is {start}" if start else "no start date is set"
        print(f"Nothing is archived: {when}.")
        print(f"Enterprises: {run.enterprises}  Due today by the 90 days: {run.due}")
    else:
        ends = run.ends
        print(
            f"Enterprises: {run.enterprises}  Due: {run.due}  "
            f"Archived: {ends['archived']}  Later: {ends['later']}  "
            f"Refused: {ends['refused']}  Failed: {ends['failed']}  "
            f"Left by a limit: {ends['left']}"
        )
    if run.oldest_due:
        print(f"The oldest that waits: due {(run.now - run.oldest_due).days} days ago")
    if ends := run.checks:
        print(
            f"Archives checked: Good: {ends['good']}  Not good: {ends['bad']}  "
            f"New: {ends['renewed']}  Damaged: {ends['damaged']}  "
            f"Later: {ends['later']}  Refused: {ends['refused']}  "
            f"Failed: {ends['failed']}  Left by the time: {ends['left']}"
        )
    if run.oldest_unchecked:
        days = (run.now - run.oldest_unchecked).days
        print(f"The archive not checked for longest: {days} days")
    if ends := run.undone:
        print(
            f"Undone: Cleared: {ends['cleared']}  Later: {ends['later']}  "
            f"Failed: {ends['failed']}  Left by the time: {ends['left']}"
        )
    for case_id, what in run.wrong.items():
        print(f"Case {case_id}: {what}")
    seen = run.due or run.checks or run.undone or run.wrong or run.stopped
    if named and not seen:
        print(f"Case {named}: neither due nor archived, or not found")
    if run.stopped:
        print(f"❌ The run ended early: {run.stopped} failed.", file=sys.stderr)


def main() -> None:
    """Console entrypoint (``fm-archive-cases``)."""
    _log_chain.install_command_logging()
    apply_root_set()
    parser = argparse.ArgumentParser(prog="fm-archive-cases", description=_SUMMARY)
    cases, minutes = "archive at most this many (300)", "begin no case after (30)"
    lost = "with --case: write its archive though uploads of it are not in storage"
    parser.add_argument("--limit", type=int, default=300, metavar="CASES", help=cases)
    parser.add_argument("--minutes", type=int, default=30, help=minutes)
    parser.add_argument("--case", metavar="ID", help="this case alone")
    parser.add_argument("--accept-missing-uploads", action="store_true", help=lost)
    args = parser.parse_args()
    if args.accept_missing_uploads and not args.case:
        parser.error("--accept-missing-uploads needs --case")
    if args.limit < 1 or args.minutes < 1:
        parser.error("--limit and --minutes start at 1")
    require_persistent_database_or_exit()
    sys.exit(run_with_container(archive_cases(args)))
