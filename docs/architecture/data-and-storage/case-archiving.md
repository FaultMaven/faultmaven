# Case Archiving

**Status:** designed, not built. Nothing on this page runs yet. The work is
[#3576](https://github.com/FaultMaven/faultmaven/issues/3576), in stages, and it stays off by
default until the last one.

A resolved or closed case becomes a read-only record after 90 days without a user turn. It is
meant for the hosted service. A self-hosted server keeps export and delete, and archives nothing.

Four operations make it up: the **mark**, the **archive**, the **trim** and the **undo**. Each holds
the gate that a case delete uses, from its first check to its last write, so none of them runs beside
another, a delete, or a turn, title call or runbook conversion in flight. A gate can lapse, so
each also locks the case's row and checks again in the transaction that writes.

## The mark

A daily job marks a case as archived when 90 days have passed since the latest of its end, its last
user turn and an undo. The last user turn is read from the case's messages. From 14 days before, the
case shows the date.

Once marked, the case leaves the lists and search. It accepts no turn, upload, edit, new share,
hand-off or conversion: these answer 409 with the error code `CASE_ARCHIVED`. Its link still works.
Whoever may read the case may read the record, checked at every read. Unsharing, deleting, and
an operator's reassignment keep working.

The mark raises the case's version, so a save that began before it fails. The database does
not refuse other late writes; the trim's check catches them.

## The archive

The archive is written under the case's own storage prefix, `{enterprise}/{case}/archive/{archive id}/`:
the case's content as JSON, a readable text, and a manifest written last. The uploaded files stay where
they are. The manifest names every other object of the archive and every upload, each with its size and
SHA-256 hash, and lists what the JSON holds. An upload that is already missing is named as missing.

- **Content only.** The archive leaves out who owns, drives or can read the case, bookkeeping columns,
  and every account id except the authors of messages. So nothing that stays allowed after the mark
  changes the content, and an erased account leaves no other trace here.
- **Never overwritten.** Each attempt writes under a new archive id. The database has one row per
  finished archive, with its manifest's hash, and the newest counts. An archive with no row is
  removed, unless the case is trimmed.
- **Repaired while it can be.** A marked case whose archive is missing or does not match gets a new
  one, until the trim.

Archiving never creates a runbook, and it leaves drafts and published runbooks alone.

## The trim

The live data stays for 60 days after the archive was written, which is longer than any backup can be
restored. Then the job checks that every object the manifest names is there and matches its hash. If
one is not, it removes nothing and raises an alert.

One transaction then locks the case's row, checks that the case is marked and not trimmed, builds the
content again from the live rows and compares it with the archive. If they are equal, it deletes
the case's rows, empties the case's own row, and records the trim. All of it commits, or none.

If the content differs, that transaction changes nothing. The job writes a new archive from the live
case, the 60 days start again, and the run reports it. The replaced archive stays, so that a damaged
live case can still be compared with it.

After the commit, the job clears the stores that a case's delete clears, except the uploads and the
runbook drafts. The orphan clean-up never removes an object under the prefix of a marked case.

The row keeps the title, the state, how the case ended, its creator, driver and enterprise. A trimmed
case never gets a new archive, because its rows no longer hold the case.

## The undo

Until the trim, an operator can undo the archiving. The case returns to the lists as it was, its
archives are removed, and the 90 days start again. After the trim there is no undo, because a
restore from the archive is not built.

## Delete, erasure and backups

A case's delete and its enterprise's erasure remove the archive with the uploads, because
both are under the case's prefix.

After a restore from backup the job decides from what it finds. A marked case without its archive
gets a new one. A case that is no longer marked loses its archive, and is archived again when it is due. The
stores are cleared again for every case trimmed in the last 60 days. A deleted case stays deleted.

## Not in the first version

A restore from the archive, archiving on request, deletion at the end of a retention
period, notice by email, a period per enterprise, a download as one file, an operator's read of
the record, and a filter for archived cases in the lists.
