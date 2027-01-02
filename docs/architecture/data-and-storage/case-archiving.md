# Case Archiving

**Status:** being built. *The mark*, *The job*, *The archive*, *Reading the record*, *The trim* and
*The undo* describe what the code does. No case is archived yet: no start date is set, and nothing
schedules the job. The work is
[#3576](https://github.com/FaultMaven/faultmaven/issues/3576), in stages. It is off by default, and
stays so: the hosted service switches it on after the last stage.

A resolved or closed case becomes a read-only record after 90 days without a user turn. It is meant
for the hosted service. A self-hosted server keeps export and delete, and archives nothing.

Four operations make it up: the **mark**, the **archive**, the **trim** and the **undo**. Each holds
the gate that a case delete uses, from its first check to its last write, so none of them runs
beside another, a delete, or a turn, title call or runbook conversion in flight. A gate can lapse,
so each also locks the case's row and checks again in the transaction that writes. A case whose gate
cannot be had is left for the next run.

The gate's stored value says when archiving holds it. A value that does not say so is a delete's.
While archiving holds the gate:

- `GET /cases/{id}` does not say `deleting`, and so still shows `archives_at`, which it leaves out
  while a delete holds the gate. Every other read answers as without the gate, the record's too.
- A turn, a title call and the writes below answer 503 `CASE_ARCHIVE_IN_PROGRESS` with `Retry-After`.
  Nothing ran and nothing was saved. The same request sent again goes on, or finds the case archived.
- A delete answers 409 `CASE_WORK_IN_PROGRESS`, as it does for any work in flight.

Most writes to a case raise its version, and the mark is refused if the version moved. These do not,
so they hold the case's lease while they run, as a turn does, and archiving cannot start beside them:
generating, editing, deleting and linking a report, a title or description typed by hand, and a
close, for its report update. Each reads the case again under the lease, as a turn and a title call
do, and checks the mark. A share and a resume hold no lease, because the archive holds nothing that
they write. A request whose lease cannot be written or read, because Redis fails, runs without one.

## The mark

A daily job marks a case as archived when 90 days have passed since the latest of its end, its last
user turn and an undo. The last user turn is read from the case's messages. From 14 days before, the
case shows the date (`archives_at` in `GET /cases/{id}`). The date is never shown later than it is:
when the job is late, it lies in the past, and the case is archived at the job's next run.

The job is switched on in a release after the one that carries it, with a start date 14 days ahead
(`CASE_ARCHIVING_START_DATE`, a day that begins at 00:00 UTC). No case is archived before that date,
and the notice shows from the day it is set. So no case is archived without its notice. Nothing
checks that the date is 14 days ahead; whoever sets it does. Without a date there is no notice and
no job, and outside the hosted service every process that reads the settings refuses to run with one.

Once marked, the case leaves the lists and search. Every request that would write to it answers 409
with the error code `CASE_ARCHIVED`: a turn, an upload, an edit, a title, a report, a new share, a
hand-off, a resume and a conversion. Two stay allowed, unsharing and deleting. A case that is marked
as being deleted too answers writes with the delete's code. A driver who leaves the team or is
deactivated is still released, and an account's deletion and an operator's reassignment keep
working. The operator's command that backfills the case outcome passes over a marked case and lists
it; once the archiving is undone, its next run writes the case. A runbook conversion that ends after
the mark leaves no notice in the case.

Its link still works. Whoever may read the case may read the record, checked at every read. From the
mark on, `GET /cases/{id}` keeps its shape and adds `archive`. Its description is a fixed text, its
counts are zero and `escalated` is false. `current_turn` is the investigation's turn number, which
leaves out asides. The title, state, how the case ended, its milestones, creator, driver and shares
stay. The trim changes nothing in this answer. The record has its own endpoint (*Reading the
record*). Every other read of what the case holds answers 409 `CASE_ARCHIVED`: messages, evidence,
files, analytics and reports, and the stored answer of a turn sent again under its key. The names of
the people the case can be handed to can still be read, and so can the runbook drafts made from it,
which are not part of the case.

The operator's list of cases keeps marked cases, because it serves to find a case. It does not show
which are archived: an operator who undoes an archiving comes with the case's id. The operator's
audited reads of a case and of its messages answer 409 `CASE_ARCHIVED` from the mark on, after the
access is recorded: after the trim they would show an emptied case as the case.

The mark is written only if the case's version is the one that was checked, and it raises that
version, so a save that began before it fails, and a save of a case loaded with the mark is refused.
Until the trim, the database does not refuse other late writes; the trim's check catches them. From
the trim on it does (*The trim*).

## The job

`fm-archive-cases` is one run. It goes through the enterprises one at a time, as the application's
database role, and begins with another one each day. One that is closed or being erased is passed
over. In each it takes the cases that are due, the one that ended first in front. For a case it:

1. takes the gate, and removes each archive of the case that no row names (*The archive*);
2. reads the case, and its version;
3. writes the archive, all three objects;
4. in one transaction, locks the case's row, looks whether it still holds the gate, and looks at the
   case again: that it is due by its times now, has the same version, and neither it nor its
   enterprise is being deleted or closed. Then it sets the mark and inserts the archive's row;
5. lets the gate go.

So a case is marked only together with the row of an archive that was written under the same gate.
Whoever takes the gate after the job asked for it in step 4 cannot write to the case's row before
that transaction has ended. A second job then finds the case marked. A write that had read the mark
before lands after it, and is left to the trim, which compares the content before it removes
anything. Stopped anywhere, the case is as it was, or it is archived.

After an error before the commit of step 4, nothing can have been committed. The job tries to remove
the three objects of its archive by their keys, and does not wait for the case's row again. What
could not be removed is logged with the case's id. The report says it too where that storage error
is the one told. An error that ends the run is told instead of it.
After an error of the commit itself, it first reads whether a row names the archive, under the
case's lock, for which a commit under way has to finish. When that cannot be read, it removes
nothing, and it does not let the gate go but stops renewing it. The gate then lapses by itself
within 30 seconds, and keeps writes out until then. A commit that lands later than that can come
after a write that the archive lacks, which is left to the trim too, or after a delete, which clears
the case's stores before it writes to the row. A run that is ended from outside lets the gate go at
once. In steps 3 and 4 it can leave objects that no row names. They are removed before the case's
next archive is written.

How a case ends:

| | What it means | The run |
|---|---|---|
| archived | It is marked | goes on |
| later | It is in use, or changed since step 2 | goes on |
| refused | An upload is not in storage, or the content or its text cannot be archived | goes on, exit 1 |
| failed | An error at this case, also a statement that the database refused for it | goes on, exit 1 |
| failed, a storage error | Storage failed at an object of it, and still answers | goes on, exit 1 |

Redis, a database or a file storage that is found not to answer ends the run at once with exit 1. A
store that only the clearing after a trim needs, and that fails once the run has begun, does not
(*The trim*, step 3). A vector store that does not answer when the command starts refuses the run, as
it does for the server: nothing is done, and it exits 1.

After an error at a case, except a storage error beside damage (*The check of the archives*), the
job asks the database something that needs no case's row. After a storage error it then asks storage
for an object that was never written, under a key that is no case's. A store that answers is taken
not to have failed: the error is that case's, however many cases have one. So storage that answers
and refuses writes, full or read-only, is not named. Every due case is tried and named as failed
until the run's time ends, which can leave none for the checks, and the run exits 1. When both
stores have failed, the database is named, because it is asked first. The case at which a run ended
is named with "the run ended at this case". An operator can archive a case whose upload is lost, by
its id (`--case`, `--accept-missing-uploads`); its archive names the upload as missing.

A run archives at most 300 cases and begins none after 30 minutes, unless told otherwise. A case
that was not archived does not count towards the 300. The trim has a limit of 300 of its own, and so
has the clearing of the stores of cases that were never cleared. Nothing bounds the time of one case
but the limits of its statements and of its calls to storage and to Redis. One of those to Redis is
made while the case's row is locked.

It reports by counts and ids alone: enterprises, cases due, how they ended, those a limit left, by
id each case that needs someone, and how long ago the oldest that waits was due. It also exits 1
when a finished case has no end time, when it saw no enterprise, and when a case that waits was due
more than 14 days ago. Before the start date, or without one, it archives no case, and takes the
gate of none that is due. It says how many cases are past their 90 days. Of the reasons above, only a
store that failed and a case without an end time then make it exit 1. The check and the clearing
below run all the same, for the cases that are marked and trimmed, and so does the clean-up that comes
first.

A run removes what an undo left, clears the trimmed cases that were never cleared (*The trim*), then
archives, trims, checks, and clears again, all of it in the same 30 minutes.

What an undo left in storage it removes first, for each case that is not archived and whose archiving was undone in the last 30 days. It
takes the case's gate and removes every archive of it that no row names. An archive that an undo
kept (*The undo*) has its row, and stays. It comes first so that
nothing else can take its time: after the 30 days no run looks at the case again, while a trimmed case
waits for its clearing as long as it takes. It cannot take much time itself. An undo is done by hand,
for one case at a time, and what it left is one listing and a few removals. So the run exits 1 when it was not done for a case, and names the case, also when it was in use
or the time had ended. When a store ends the run there, the run exits 1 and names the case at which it
ended, if it was at one, but not those that still wait. It has then counted no case that is due, and
its report begins with the words that it ended early. An enterprise that is closed is not looked at.
What is left there goes with its erasure, if it is erased.

### The check of the archives

When the trim is done too, and in the time that is left of the 30 minutes, the run looks
at the archive that counts of each marked case. It reads the list of them from every open enterprise
first, and then goes over all of them in one order: those never checked, then the one checked
longest ago. So the order holds across enterprises, and every case is looked at bound to its own.
Each look holds the case's gate.

| The case | What is looked at | Not good |
|---|---|---|
| not trimmed | the manifest against its hash, and the sizes of the content and the text | it gets a new archive |
| trimmed | all three objects in full, against their hashes | it is reported, and nothing is written or removed |

The uploads are not read. A content or a text that was changed and kept its size is therefore found
for a trimmed case only. Until the trim the rows still hold the case, and the trim reads everything.

**A case is trimmed when its content is gone, whatever the rows of its archives say.** The row that
says so can be lost, by hand or in a partial restore. The case itself then still shows it: its own
row has the description and the empty `metadata` that the trim writes in one statement. No save
stores such `metadata`. Where the case's own row was put back too, nothing shows it: see *Delete,
erasure and backups*.

Such a case is "Damaged" at every run, also if another row is there, because that can be of an older
archive, or of one written after the content was gone. Nothing is written or removed, and it cannot
be undone. An operator has to repair the rows of its archives by hand, in one transaction:

1. Delete each row that was written after the content was gone. The newest row counts. With one of
   those left, every run counts the case as "Later" and none reads the only copy.
2. Put the lost row back, or, if it is there as it was before the trim, set its `trimmed_at` again.

The next check then reads that archive in full.

A manifest that is not used (*The manifest*) is not good either.
A good archive gets the time of the check (`checked_at`), and nothing else of the case changes.

**A new archive** is written as in steps 3 and 4, without a mark: in place of being due, the case has
to be marked, not trimmed, not being deleted, and of an open enterprise. The old row stays, the
newest counts, and the 60 days start again. An upload that is not in storage is refused as for a case
that is due, and `--case` with `--accept-missing-uploads` accepts it here too. The new archives are
written after every other case was looked at, because each reads all uploads of its case again, and
one that is refused is tried again at every run.

No new archive is written while an upload differs from the one archived, with
`--accept-missing-uploads` too. It would take the altered file, and the case would be trimmed by it
60 days later. The case is refused and named, with the uploads that differ, at every run that would
write a new archive of it, and from its 60 days on at every run that compares it, until each is put
back from a backup. Beside a good archive it is not seen before those 60 days, as the check reads no
uploads.

The same holds when a case is archived again that an undo left with its archives (*The undo*): its
uploads are compared with those of the archive that counts. A case with an altered upload is refused
and named at every run, and stays a live case, until the upload is put back.

What was archived is known by the manifest of the archive that counts. An older archive of the case is
not asked, even if it still knows the hash. Three kinds of upload are not compared, and the new
archive takes them as they are:

- Without a manifest that can be used, all of them. The report says of the case that its uploads were
  not compared, and so does a line of the log. Of a case that is archived for the first time it says
  nothing: there is nothing to compare them with.
- An upload that the manifest names as missing, which an operator had accepted, and that is in storage
  again.
- An upload that the manifest does not name, which a write that lands after the mark can leave.

The report does not say of the last two that they were not compared. Where the archive is damaged, it
names the damage alone. Where it is whole, they are what the trim finds: the report then gives the
upload that is there again by its id, or says that the case's content differs.

A storage error says nothing about an object. Where another object of the archive is not good, the
one that could not be read is named beside it as not read, and storage is not asked whether it
answers. If it is gone, the next look or the new archive ends the run. Where there is neither, the
run ends without naming storage, and exits 1. Without damage the error is the case's failure, or ends
the run, as above.

A case is named with what is wrong with its archive as soon as that is found, and stays named when a
store ends the run or the time ends before the new archive, or when the case is then in use. Only a
new archive that this run writes replaces those words, and a refusal or a failure is added to them.
If another run wrote one between the two looks, the case is counted as good and stays named. In the
line of counts it is "Damaged" alone if it is trimmed. Otherwise it is "Not good", and is counted
once more by what became of its new archive, unless the run ended first. `--case` takes one case
alone.

A run that a signal ends prints no report, so it names no case. It exits 1. No check of an archive
that was not good is recorded, so the next run with time for the checks looks at the case again.

The run exits 1 when an archive was not good, also when a new one was written, when a case failed or
was refused, and when an archive that was not found good in this run was last found good, or else
written, more than 7 days ago. A case in use is looked at by the next run.

## The archive

The archive is written under the case's own storage prefix,
`{enterprise}/{case}/archive/{archive_id}/`, as three objects: the case's content (`content.json`),
a readable text (`case.txt`) and, last, a manifest (`manifest.json`). The uploaded files stay where
they are. None of the three has the sidecar that the orphan clean-up reads, so it never deletes them.

- **Content only.** The archive leaves out who owns, drives or can read the case, bookkeeping
  columns, the organization, and every account id except the authors of messages, inside JSON
  columns too. One list in the code (`modules/case/infrastructure/archiving/content_list.py`) says
  what is left out. Tests classify every column of every table of a case, and the keys inside its
  JSON: the fields of each model, and the keys the code writes when a test runs it. So nothing
  that stays allowed after the mark changes the content. A key written only on a path the test does
  not run is not seen. No archive is written while a value or a key inside its JSON is an account id
  known to the case.
- **What nothing catches.** A name or an email address in a text, or in JSON whose keys are free,
  stays in the archive. So does an account id that is in none of the places the list names, or that
  stands inside a longer text.
- **Read in one snapshot.** All of the content is read in one open transaction that sees one state of
  the database, `REPEATABLE READ` on PostgreSQL. The builder refuses to read in any other. On
  PostgreSQL the writer locks every table it reads (`ACCESS SHARE`) before its first query, because
  that query takes the snapshot. A migration that changes one of them then waits until the content is
  read. The writer waits for its locks for 0.8 seconds in all, less than PostgreSQL's default
  `deadlock_timeout`, and then gives up, so that a migration is not ended for its sake.
- **The tables of the snapshot.** On PostgreSQL the builder also fails, and the attempt is made again
  later, when a table it reads is not the file the snapshot knows. A table that was truncated,
  rewritten or made again after the snapshot can look empty in it. `VACUUM FULL` and `CLUSTER` hide
  no rows, but the builder cannot tell them apart. A partitioned table has no file and is always
  refused.
- **All of the case.** Every row is found by the case's key alone. A row that names another
  enterprise makes the attempt fail. Row-level security hides such a row before the builder can see
  it: a session bound to an enterprise leaves it out without an error.
- **Never overwritten.** Each attempt writes under a new archive id. The database has one row per
  finished archive, with its manifest's hash, and the newest counts.
- **Repaired until the trim.** A marked case that is not trimmed gets a new archive, and its 60 days
  start again, when it has none that counts, or when the daily check finds an object the archive
  itself wrote missing or different. A lost upload is not repaired this way: see the trim.
- **Without a row.** A run that was killed, a removal that failed, a commit whose outcome could not
  be read or an undo that stopped after its commit can leave an archive, or part of one, that no row
  names. Nothing searches the storage for them: they are removed where their case is handled, just
  before it gets its next archive, by an undo, and by each run for 30 days after an undo, always
  under the case's gate. So what is left of a marked case stays while its archive is good, and goes
  with its next one or with the case. What storage cannot list or remove then is logged with the
  case's id, and the case is archived all the same. The case's row is locked and its archives' rows
  are read first. A run that still writes one has lost the gate by then: it has locked that row
  already, and is waited for, or it gets no row. Of a trimmed case, whatever its rows say, and of a
  marked case without any row, nothing is removed. A key that storage lists is used only if it is
  exactly that of an archive's object of this case. A row that names another enterprise is hidden by
  row-level security and protects nothing where the case has another row; the code writes none.

Archiving never creates a runbook, and it leaves drafts and published runbooks alone.

### The manifest

The manifest is JSON of at most 8 MiB. It holds its format, the archive, enterprise and case ids, a
time just before the snapshot, the layout number of the readable text, and:

- **The archive's objects:** the key, size and SHA-256 hash of the content and of the text.
- **The uploads:** every row of `uploaded_files`, with the key, size and hash of its stored bytes. A
  row that has no key and an object that is not in storage are marked as two different things. A
  storage error is neither: it stops the attempt. So does a key that is not under the case's own
  prefix, or is under `archive/`.
- **The content list:** the tables and columns the content holds, and what is left out.

The manifest's own hash is not in storage: it goes into the archive's database row. A check starts
from that hash. It reads each object by its key, compares the size first, and downloads the object
only when the size is right. A manifest that is too large, has another hash, an unknown format or
another form, or names a key outside the case is not used.

### The readable text

The text is made from the bytes of the content and nothing else: title, description and state, the
conversation in order, then files, evidence, hypotheses, solutions as they were proposed, without
whether they were carried out, and reports. Every version of a report is there, with its number and
whether it is the current one or was replaced. It says "User", "Assistant" or "System" for who
spoke, not which account. Only the archive's headings and labels start a line. Every line of text
from the case is indented by four spaces, whatever kind of line break came before it, so that it
cannot pass for a heading or a speaker. A stored text is never made again: a new layout is for new
archives only. A case whose text would be over 32 MiB is not archived, because its record could not
be read.

### What an archive does not protect against

- **A change before it was written.** The hash of an upload is of the bytes found in storage then.
  Nothing compares them with what the user sent.
- **Someone who can write both storage and the database.** They can replace an archive and its hash.
- **Characters that move the cursor.** The text keeps control characters and marks that change the
  writing direction, so a terminal can show a line elsewhere than it stands.

### The form of the content

The same rows, read with the same list, always give the same bytes. The list is the manifest's own
when an old archive is compared, so a table or column added later changes nothing. The form is
`{"format":1,"tables":{…}}` in UTF-8 without white space, where each table is an array of its rows:

- **Order.** Object keys, tables and columns are sorted by code point; rows by the primary key, text
  by code point and numbers by value.
- **Rows.** Every listed column is present, and SQL `NULL` is `null`.
- **Numbers** have one spelling everywhere, inside JSON too: no exponent, no trailing zeros, no
  negative zero, so `1.0` is `1`.
- **Times** are UTC with microseconds: `2026-01-02T03:04:05.600000Z`. A stored time without a zone
  is UTC.
- **Text** is not changed. Only `"`, `\` and the control characters below U+0020 are escaped.
- **No form.** NaN, infinity and text that UTF-8 cannot encode stop the archive from being written.

## Reading the record

`GET /cases/{id}/record` answers `{archived_at, text}`. The text is the archive's readable text. A
client shows it as plain text, never as Markdown or HTML. The caller's access to the case is checked
at every read, as for `GET /cases/{id}`, before the archive's row or storage is looked at.

One function finds the archive that counts: the newest by `written_at`, then by `archive_id`. The
storage keys are built from the case's own enterprise and id, and a row that names another enterprise
is refused. Only the manifest and the text are read, each checked against its hash before anything is
answered. A text over 32 MiB is refused without being loaded; no such archive is written.

The table and the sentence below it begin after the caller is authenticated:

| What is found | Answer |
|---|---|
| The caller may not read the case | 404 `CASE_NOT_FOUND` |
| The case is not archived | 404 `CASE_RECORD_NOT_FOUND` |
| The case is archived, and its archive is missing or cannot be read, or its storage fails | 503 `CASE_RECORD_UNAVAILABLE`, `Retry-After` |
| The database could not be reached, or did not answer in time | 503 `DATABASE_UNAVAILABLE`, `Retry-After` |

Any other failure of the database is a 500 on this route: a connection lost in the middle of a query
is one.

A missing or changed record is therefore an error, never an empty record. A delete, an undo or a
repair can take the archive away during a read, so on an error the case and the newest row are read
once more, and the answer follows from them. An error is logged, with the ids of the case and the
archive, only when the second look finds the same archive, or none again, and no delete of the case
runs.

Three things are not offered:

- **The content JSON.** It holds excerpts of the runbooks that answers were based on. Those are shown
  to each reader by that reader's own access, and one stored file cannot do that.
- **An uploaded file's bytes.** No endpoint gives them for a live case either. The text names the
  files.
- **An operator's read of the record.**

## The trim

The live data stays for 60 days after the archive that counts was written, which is longer than any
backup can be restored. Then `fm-archive-cases` compares the case with that archive. Only with
`--trim` does it remove anything. Without it, it goes to the end of the comparison, rolls back and
names the cases that would be trimmed. Before the start date, or without one, it does neither.

A run with `--trim` goes in this order. After what an undo left (*The job*), it clears the stores of the trimmed cases that were never
cleared, archives the cases that are due, trims, and checks the archives. Last, in the time that is
left, it clears again the stores of the cases cleared before. Of one case, under its gate:

1. **Check.** Every object the manifest names must be there and match its hash, uploads included.
   Nothing is removed otherwise.

   | What is found | What the job does |
   |---|---|
   | An object the archive itself wrote is missing or differs | it writes a new archive |
   | An upload that the manifest names as missing is in storage: storage that was not there when the archive was written looks the same | it writes a new archive |
   | An upload that the manifest names as missing still is | it goes on |
   | Any other upload is missing or differs | it reports the case as refused, at every run that compares it |

   An upload lost or altered since the archive was written is put back from a backup. Only where that
   cannot be done the operator undoes the archiving, which does not look at uploads (*The undo*): the
   next archive then names a lost one as missing, and takes an altered one as it is if no archive was
   kept. Until then no run writes a new archive of a case with an altered one, also when the archive is damaged (*A new
   archive*).
2. **One transaction,** at `READ COMMITTED` and without a savepoint.
   1. It locks the case's row `FOR UPDATE`, asks whether it still holds the gate, and locks every
      other row of the case, in each table after the ones that its rows name. A new row needs a lock
      on the row it names, so from then on none can come, change or go. A lock that is not had within
      0.8 seconds, divided among the tables, or a deadlock leaves the case for the next run. SQLite
      has one writer, and the transaction begins as that.
   2. It reads the case again: marked, not trimmed, not being deleted, of an open enterprise, and with
      the archive of step 1 as the one that counts.
   3. It builds the content again from the live rows, with the tables, columns and left-out paths that
      the manifest lists, and compares its hash. The list has to name every table that the code names.
   4. If they are equal, it deletes the rows of each table, the link rows before those they link and
      the evidence before the uploads it names. It compares the rows that were locked, in the content
      and deleted, table by table, and rolls back if they are not as many. It empties the case's own
      row and raises its version. Last it writes `trimmed_at`, on exactly the archive of step 1.

   All of it commits, or none. After an error of the commit itself it reads `trimmed_at` under the
   case's lock, as the job does after writing an archive. Where that cannot be read, the run ends.
3. **Clear the stores.** After the commit, the job clears the stores that a case's delete clears:
   traces, session pointers, vectors, redaction placeholders and stored answers. Two are left out by
   name: the uploads, whose eraser would take the archive too, and the runbook drafts. Then it writes
   `cleared_at`. Where a store fails, that time stays as it was. Every run with `--trim` begins with
   the cases that were never cleared, which repairs a run that stopped here. It ends with clearing
   again those trimmed in the last 60 days, the one cleared longest ago first, for as long as it has
   time.

   A store that fails at a case, once the run has begun, is then asked for a case that is none. If
   that fails too, the store is down. If Redis, the database or the file storage does not answer
   either, the run ends, as everywhere. Otherwise only the clearing ends: the run names the store,
   clears no case any more, archives, trims and checks as ever, and exits 1. The command does not ask
   the trace store when it starts, so one that is down by then, or cannot be used, ends the clearing
   alone too. A vector store that is down by then refuses the run (*The job*).

   A case that waits for its clearing is counted, and the run says how long ago the one that waits
   longest was cleared, or else trimmed. After more than 7 days the run exits 1, without `--trim` too.

**If the content differs,** the transaction changes nothing. The job writes a new archive from the
live case, as the check of the archives does, and the 60 days start again. The run names the case
and exits 1. The replaced archive and its row stay until the case or its enterprise is deleted,
also when the archiving is undone, so that a damaged live case can still be compared with it and
repaired. A listed table or column that is gone
counts as a difference, and so does a migration that rewrites content, and a table that the code's
list gained since.

**What goes without a copy:** the receipts of turns and the rows of spend per turn, which the list
leaves out by name, and every column that the archive's own list does not name. A column added after
the archive was written is one: it is not a difference, and what a migration put into it is lost
([Database Migrations](../../guides/database-migrations.md)).

**What stays:** the case's row; the case's shares, so that links still lead to the record; the
uploads and the archive. The orphan clean-up passes over every upload of a case that is marked or has a
row in `case_archives`: an undo can keep the archive of a case that is not marked any more, and that
archive names the uploads. It asks the database which cases these are before it deletes anything, and
deletes nothing if it cannot ask.

The row holds what `GET /cases/{id}` shows of an archived case:

- **Kept:** the title, state and source, how and when the case ended, its other times, creator,
  driver, enterprise and organization, the number of turns without progress, the marks and the time
  of an undo.
- **Set:** the description to the fixed text, the turn number to the investigation's. Of the progress
  only what the milestones are read from stays, and the outcome's record without its texts: the
  milestones and the closing line are made from its codes, ids and turn numbers.
- **Emptied:** every other column that holds something of the case.

One function (`archiving/emptied_row.py`) decides this for every column. Tests fail for a new column,
and for a new string field of the record, until it is classed.

**What the operator sees afterwards.** The list of cases shows the turn number without the asides;
its other fields are as before. The gauge of cases by state still counts the case. The two gauges of
turns and duration look at cases that ended in the last 7 days, which a trimmed one never did. The
usage totals per day stay. The spend per turn is kept for 90 days by default, and the last user turn
of a trimmed case is at least 150 days old.

**What the database refuses for a trimmed case.** Triggers refuse a new row in every table whose
rows name the case and go with it, a new archive row included, and an update of the case's own row
that names a column the archive holds or either of its two archiving times. So a write that waited
for the trim, or came from an older server, adds nothing to an emptied case, and a trimmed case
cannot be un-archived.
The caller is answered as for any archived case, 409 `CASE_ARCHIVED`. Everything else stays possible:
a driver's release, a reassignment, an account's deletion, unsharing, and the case's delete.

**After the trim the archive is the only copy.** A trimmed case never gets a new one, because its
rows no longer hold the case. If its archive is missing or does not match, an alert fires and
nothing of the case is removed. The operator puts the archive back from a backup. Where none holds
it, the content is lost, and the alert ends when the case is deleted.

## The undo

Until the trim, an operator can undo the archiving of a case, by its id and its enterprise's:
`fm-undo-case-archiving`, with `--dry-run` or `--yes`. It runs as the application's database role. A
dry run goes the same way up to the first write. It says when the case was archived, when it can be
trimmed at the earliest, and of the archives that have a row which one an undo would remove and which
it would keep, and why. What storage holds besides, and no row names, goes too, and the dry run does
not list it. No title and no text of a case is printed.

Three sentences say what becomes of the archives. A row in `case_archives` is an archive that nothing
may take. An undo removes only the one archive that it compared with the live case and found equal,
the one that counts. The mark only makes the case read-only.

It takes the case's gate and reads the manifest of the archive that counts. One transaction then

1. locks the case's row, before it reads anything, and looks whether the gate is still held;
2. reads the case and the rows of its archives. If another archive counts by now, it changes nothing;
3. locks every other row of the case and compares the content with the archive, as the trim does
   (*The trim*, step 2), and waits for no lock longer than the trim does;
4. clears the mark, stores the time of the undo and raises the version, and leaves `updated_at`;
5. if the case is equal, deletes the row of that archive, and no other;
6. writes a row in `user_audit_log`: the case, the id of the archive that it removes or why it
   removes none, and the account and host that ran the command, which nobody has authenticated.

After the commit it removes the archive whose row it deleted, also if the gate was lost: no new row
can name it. Then, if it still holds the gate, it removes every archive of the case in storage that
no row names. It prints the ids that it kept, those that it removed and those that may be left. In the
last case it exits 1, and running it again finishes it, as the daily run does for 30 days (*The job*).

**If the case is not found equal,** it is live again all the same, and every archive stays, with its
row. That is so when its content differs, when the archive's list of tables is not that of the code,
and when the manifest is missing, damaged or not given by storage. The undo says why, names the
archives and exits 1. A late write can be such a difference, and so can a loss: then the archive has
what the live case has not. A driver's release, an unshare and a reassignment are none.

**The undo does not look at uploads.** A lost or an altered one is no difference to it, and the
archive that knew the hash goes. So an altered upload is put back first. Otherwise, if no other archive
was kept to compare it with, the altered file is what is archived next time, and nothing says so.

**An older archive is never removed,** also where the case is equal to the newest. It can hold what the
live case lost before the newest was written from it. The undo names it as not compared and exits 0.
An archive that was kept, for either reason, goes only with the case's delete or the enterprise's
erasure. No clean-up takes it, nor does a later undo: when the case was archived again, that one
compares and removes the newest alone. Nobody can read a kept archive through the product.

The case is served as before the mark, but for a higher version and a new date: its 90 days start
again at the undo.

| | What it does |
|---|---|
| The case is trimmed, or its own row is the one that the trim writes | Refused. Its archive is the only copy, and a restore from it is not built. The code asks before it writes: the database refuses to clear the mark of such a case, but not to delete the row that says that it is trimmed |
| No such case in the enterprise, or it is being deleted | Refused |
| The case is archived and has no archive's row | Refused. The mark and the row are one transaction, so a row was lost. The next daily run writes a new archive, and then it can be undone. While an upload of the case is not in storage that run refuses it, and the new archive takes `fm-archive-cases --case` with `--accept-missing-uploads` |
| The case is in use, the job or a delete has its gate, or a row of it is locked | It changes nothing and exits 1 |
| The case is not archived | There is nothing to undo. It removes what storage still has of its archives and no row names, names those that an earlier undo kept, and exits 0 |
| The commit was not answered | It reads under the case's lock whether the row is gone, as the job does. When that cannot be read, or when it was to keep all of them, it removes nothing, exits 1 and lets the gate lapse |

An undo that was refused, or that failed before its commit, changed nothing. A content that has no
form (*The form of the content*) cannot be compared, and is refused.

**Not brought back:** a driver's release, an unshare and a reassignment made while the case was
archived, and the notice in the case of a runbook conversion that ended then.

## Delete, erasure and backups

A case's delete and its enterprise's erasure remove the archive with the uploads, because both are
under the case's prefix. Archiving that lost its gate can still write its objects after a delete's
last clearing. `fm-finish-deletes` clears the stores of each finished delete and erasure again on
every run, for as long as its record is kept, so those objects go with its next run. It has to be
scheduled wherever the job is.

After a restore from backup the job decides from what it finds. A marked case that is not trimmed
and has no archive gets a new one; a trimmed case never does, as *The trim* says. A case that is no
longer marked is archived again when it is due. What storage has of its old archive goes then if no
row names it, and stays if one does. An undo made after that backup was taken is lost with it, and the
operator repeats it. A deleted case stays deleted.

The undo removes the archive that counts only if it found the case's live rows equal to it.
Which archive counts is what `case_archives` says: the rows of a case, those of its archives included,
are restored together and from a backup no older than storage; otherwise the case is repaired by hand
before any command runs on it.

## Not in the first version

A restore from the archive, archiving on request, deletion at the end of a retention period, notice
by email, a period per enterprise, a download as one file, what *Reading the record* lists as not
offered, and a filter for archived cases in the lists.
