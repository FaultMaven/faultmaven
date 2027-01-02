"""Give every stored case that needs one its case outcome record (#2615 stage S1):
a case without one, a terminal case whose record no terminal write folded, or
a case whose record is of an older shape (#2811).

``progress.outcome`` is written at the end of each decision cycle and at both
terminal transitions (``core/investigation/outcome.py``), so a case stored
before that release has none until it next takes a turn, and a terminal case
never takes one. This command computes the record once for each stored case
without one, **from the case as stored**: a fold over no prior (ruled
2026-11-09 on #2636). Verdicts overwritten in place before the record existed
cannot be recovered by any computation, so none is attempted.

It also repairs one record: a terminal case's record that no terminal write
folded (``CaseOutcome.folded_under`` is an open state). That is what a
terminal transition leaves when its record write raised (the write is in
shadow, so the transition went on): the record still holds the open case's
closure, which is not final. The repair folds over that stored record, so its
final verdicts (a FAILED window, ``accepted_in_turn``) are carried, while the
closure, folded open, is read off the closed case.

And it rewrites a record of an older shape (``CaseOutcome.shape`` below
``CURRENT_OUTCOME_SHAPE``, raised by every change that adds or changes a
field): a field the stored record lacks would read as its default, not as
what the case holds. **Run it after each release that raises the shape.** The
rewrite folds over the stored record: the verdicts it held final are carried
and marked so, and no new final verdict is minted (ruled 2026-11-15 on #2811:
a first record mints, a re-shape does not). A repair mints, as the terminal
write it stands in for would have.

Usage (``fm-backfill-case-outcome``, installed with the package)::

    fm-backfill-case-outcome --dry-run
    fm-backfill-case-outcome --yes
    # Under TENANT_PROVIDER=multi, once per tenant:
    fm-backfill-case-outcome --enterprise-id <enterprise-id> --yes

In a Kubernetes deployment, run it in the API pod::

    kubectl exec -i deploy/faultmaven-api -- fm-backfill-case-outcome --yes

The precondition it serves
--------------------------
There is no legacy read path: no reader computes a record when it meets
``None``. So this runs after the release that writes the record, or raises its
shape, and before any release that switches a reader onto a field it adds
(#2636's stage R, or #2615's S2). After that, a reader meeting ``None`` or an
older shape is a defect.

What it writes
--------------
Only the ``progress`` blob, compare-and-swap on ``version``
(``ICaseRepository.save_progress``): the version is bumped, so a turn that
loaded the case before the write fails its save with a version conflict rather
than writing the old progress back, and ``updated_at`` is kept, so no user's
case list re-sorts. No save-time derivation runs (no offer lapses). A write
that loses the version race is tried again from a fresh load
(``update_case_with_retry``): tried up to three times in all.
Each disagreement a written record carries is counted once, after its save,
on the attempt that saved it, and printed per case (a CLI process's counter
is never scraped); a dry run counts nothing (#2689). It marks no unbound
re-check told: the next verified narrated turn tells each once (#2555).

A case that needs a record while work on it is in flight (a turn, a task one
spawned, or a title call holds its lease on some replica:
``CaseDeleteGate.work_in_flight``, the lease a delete reads) is skipped and listed, and so is one whose lease
cannot be read; a re-run picks them up. A case that does not need a record is
left alone, and its lease is not read. Under standalone the lease store lives
in the API's own process, which this command cannot see: run it with the API
idle there.

A case needs a record when it has none, when its record is of an older shape
or holds no grade (a pod of an older release saved it), or when it is terminal
and no terminal write folded the record it has (``needs_record``). Only such a
case is written
and every other case is left alone, so the command is idempotent: a run straight
after a writing run (not ``--dry-run``) that exited 0 writes nothing. A run that
skipped or failed cases leaves them for the next. A case being deleted takes
no write and is passed over, as one deleted since the list was read is. An
archived case is passed over too, counted and listed: no later run writes it,
unless its archiving is undone first.

Under ``TENANT_PROVIDER=multi`` RLS scopes every case read to the enterprise
bound in the tenant context, so ``--enterprise-id`` is required and the command
runs once per tenant, as ``fm-reassign-cases`` does.

A case whose outcome cannot be computed (a derivation raises), or whose write
fails three times, is counted and listed, and the run goes on to the next case.

Exit codes
----------
| 0 | every case that needs a record has one, but for a case being deleted or archived, or a dry run that found nothing else |
| 1 | refused (nothing written), or one or more cases failed (the rest written) |
| 2 | argparse usage error (a bad flag), reserved by argparse |
| 3 | one or more cases were skipped for work in flight and none failed (the rest written): re-run |

A failure outranks a skip: a run that both skipped and failed cases exits 1.
"""

from __future__ import annotations

# First: the process outputs go through the log chain from here on (#2888).
from faultmaven.cli import _log_chain  # isort: skip

import argparse
import sys
from typing import Any, Optional

from faultmaven.cli._confirmation import require_confirmation
from faultmaven.cli._container import run_with_container
from faultmaven.cli._database_gate import require_persistent_database_or_exit
from faultmaven.cli._refusal import refusal_text
from faultmaven.config.tls_root_set import apply_root_set

#: argparse's ``description``. A literal, not derived from ``__doc__``: ``python
#: -OO`` strips docstrings.
_SUMMARY = (
    "Compute the case outcome record once for every stored case that needs "
    "one, from the case as stored (#2615): a case without a record, a "
    "terminal case whose record no terminal write folded, or a record of an "
    "older shape or that holds no grade (a pod of an older release saved it)."
)

#: The exit status of a run that skipped a case for work in flight.
EXIT_SKIPPED = 3


class _Leave(Exception):
    """The case is not written: ``why`` says why, ``skipped`` whether a
    re-run should pick it up, ``would_write`` whether a dry run left it."""

    def __init__(
        self, why: str, *, skipped: bool = False, would_write: bool = False
    ) -> None:
        super().__init__(why)
        self.why, self.skipped, self.would_write = why, skipped, would_write


def needs_record(case: Any) -> bool:
    """Whether the case needs its record computed: it has none, it is of an
    older shape or holds no grade (a current-shape record an older pod saved
    without folding, which drops the fields it does not know, #3216), or the
    case is terminal and no terminal write folded it."""
    from faultmaven.modules.case.contracts import CURRENT_OUTCOME_SHAPE

    record = case.progress.outcome
    return (
        record is None
        or record.shape < CURRENT_OUTCOME_SHAPE
        or record.cause.grade is None
        or _repairs(case)
    )


def _repairs(case: Any) -> bool:
    """A terminal case whose record no terminal write folded."""
    record = case.progress.outcome
    return (
        record is not None and case.is_terminal and not record.folded_under.is_terminal
    )


async def backfill_case_outcome(
    *,
    enterprise_id: Optional[str],
    dry_run: bool,
    repository: Any = None,
    gate: Any = None,
) -> int:
    """Run the backfill. Returns the process exit code.

    ``repository`` is an ``ICaseRepository`` to read and write through, and
    ``gate`` the ``CaseDeleteGate`` whose lease read skips a case with work in
    flight; by default the container's, composed here (a test passes its own).
    """
    from faultmaven.cli._tenant import EnterpriseRefused, bind_and_load_enterprise
    from faultmaven.core.investigation.outcome import compute_case_outcome
    from faultmaven.exceptions import CaseArchivedError, CaseBeingDeletedError
    from faultmaven.modules.case.contracts import WritePoint
    from faultmaven.modules.case.exceptions import CaseNotFoundError
    from faultmaven.modules.case.utils.retry import update_case_with_retry
    from faultmaven.providers.tenancy.factory import (
        BUILTIN_MULTI,
        requested_tenant_provider,
    )

    print("=" * 80)
    print("Backfill Case Outcome")
    print("=" * 80)

    if requested_tenant_provider() == BUILTIN_MULTI and not enterprise_id:
        print(
            "\n❌ TENANT_PROVIDER=multi scopes every case read to one enterprise, "
            "so --enterprise-id is required: run this once per tenant. Nothing "
            "was written."
        )
        return 1

    if repository is None:
        from faultmaven.container import container

        print("\nInitializing...")
        await container.initialize()
        repository = container.get_service("case_repository")
        gate = getattr(container.get_case_service(), "delete_gate", None)
    if enterprise_id:
        try:
            enterprise = await bind_and_load_enterprise(enterprise_id)
        except EnterpriseRefused as exc:
            print(f"\n❌ {refusal_text(exc)}")
            return 1
        print(f"\nEnterprise:   {enterprise.name} ({enterprise_id})")

    async def _apply(case: Any) -> None:
        case.require_unmarked()
        if not needs_record(case):
            raise _Leave("it has a record")
        if gate is not None:
            try:
                busy = await gate.work_in_flight((case.enterprise_id, case.case_id))
            except Exception as exc:  # noqa: BLE001 — unread is refused
                raise _Leave(
                    f"its lease could not be read ({exc})", skipped=True
                ) from exc
            if busy:
                raise _Leave("a turn or its task is in flight", skipped=True)
        repair = _repairs(case)
        repairing[case.case_id] = repair
        # Over the stored record: none for a case without one (ruled on
        # #2636), and for a repair the record the terminal write left, whose
        # final verdicts carry while its open closure does not. A first
        # record and a repair mint finals; a re-shape does not (#2811).
        record = compute_case_outcome(
            case.progress.outcome,
            case,
            at=WritePoint.REPAIR if repair else WritePoint.BACKFILL,
        )
        if dry_run:
            raise _Leave("dry run", would_write=True)
        case.progress.outcome = record

    case_ids = await repository.list_all_case_ids()
    already = 0
    archived: list[str] = []
    written: list[str] = []
    repairing: dict[str, bool] = {}
    counted: dict[str, list[str]] = {}
    skipped: list[tuple[str, str]] = []
    failed: list[tuple[str, str]] = []
    for case_id in case_ids:
        try:
            # Counted once, after the save, on the attempt that saved (#2689).
            counted[case_id] = []
            await update_case_with_retry(
                repository,
                case_id,
                _apply,
                save=repository.save_progress,
                counted=counted[case_id],
            )
            written.append(case_id)
        except _Leave as left:
            if left.skipped:
                skipped.append((case_id, left.why))
            elif left.would_write:
                written.append(case_id)
            else:
                already += 1
        except (CaseNotFoundError, CaseBeingDeletedError):
            continue  # deleted since the list was read, or being deleted
        except CaseArchivedError:
            archived.append(case_id)
        except Exception as exc:  # noqa: BLE001 — one case never stops the run
            failed.append((case_id, f"{type(exc).__name__}: {exc}"))

    repaired = [i for i in written if repairing.get(i)]
    verb = "would be written" if dry_run else "written"
    print(f"\nCases:        {len(case_ids)}")
    print(f"Have one:     {already} (left alone)")
    print(f"Records {verb}: {len(written)} ({len(repaired)} repaired)")
    for case_id in repaired:
        print(f"  - {case_id}: a terminal record no terminal write folded")
    # Printed: a CLI process's counter is never scraped.
    found = {i: keys for i, keys in counted.items() if keys}
    print(f"Disagreements counted: {sum(len(k) for k in found.values())}")
    for case_id, keys in found.items():
        print(f"  - {case_id}: {', '.join(keys)}")
    if archived:
        print(f"Archived:     {len(archived)} (read-only; passed over)")
        for case_id in archived:
            print(f"  - {case_id}")
    if skipped:
        print(f"Skipped:      {len(skipped)} (work in flight; re-run to write them)")
        for case_id, why in skipped:
            print(f"  - {case_id}: {why}")
    if failed:
        print(f"Failed:       {len(failed)} (not written; re-run once fixed)")
        for case_id, reason in failed:
            print(f"  - {case_id}: {reason}")
    if dry_run:
        print("\nDry run — nothing was written. Re-run with --yes to write.")
    if failed:
        return 1
    return EXIT_SKIPPED if skipped else 0


def main() -> None:
    """Console entrypoint (``fm-backfill-case-outcome``)."""
    _log_chain.install_command_logging()
    apply_root_set()
    parser = argparse.ArgumentParser(
        prog="fm-backfill-case-outcome",
        description=_SUMMARY,
        epilog=(
            "Runs after the release that writes the record and before any "
            "release that switches a reader onto it, and after each release "
            "that raises the record's shape. Idempotent: only a case that needs "
            "a record (none, an older shape, or a terminal case's record no "
            "terminal write folded) is written, so a run straight after a writing run "
            "that exited 0 writes nothing. Exit 1 "
            "when any case failed, else 3 when any was skipped: a failure "
            "outranks a skip."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--enterprise-id",
        default=None,
        help=(
            "Enterprise to backfill (an id, not a slug). Required under "
            "TENANT_PROVIDER=multi, where the run is per tenant"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute and report what would be written, and write nothing",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Confirm the write (required)",
    )
    args = parser.parse_args()

    require_confirmation(
        parser,
        args,
        "This writes a case outcome record onto every stored case that needs "
        "one: a case without a record, a record of an older shape, or a "
        "terminal case whose record no terminal write folded.",
    )

    require_persistent_database_or_exit()

    sys.exit(
        run_with_container(
            backfill_case_outcome(
                enterprise_id=args.enterprise_id,
                dry_run=args.dry_run,
            )
        )
    )
