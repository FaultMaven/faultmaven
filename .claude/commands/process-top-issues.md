---
description: Run one round of issue processing — settle the last round, propose items and the questions blocking others, build what is approved, report. Opens PRs and files what it finds; never merges.
---

# /process-top-issues

**How every round works:** fix each item it takes on at its root, never its symptoms alone (only an owner ruling
leaves a root unfixed); keep `main` green; keep each fix no larger than the defect needs; never hide or close an issue
to lower the open count. The owner merges on your `## Merge-ready` comment without reading the diff, so every PR you
hand over must have been through the full review chain in step 4. When another rule in this file conflicts with one
of these, say so under *Needs your call*; a change the owner rules goes through *Changing this file*.

This file defines the rules for processing backlog issues, and is self-contained. Memory notes point here and never
restate it; where they disagree, this file wins.
**Changing this file:** you propose the edit as a PR, it goes through step 4 with a design critique, and the owner
merges it; an edit replaces or tightens an existing rule where it can.

**Roles.** The owner rules on questions, approves rounds, and merges. You (the owning agent) propose, plan, verify
and report. Lanes (subagents) each implement one plan you wrote, in their own worktree; at most four run at once.
Reviewers are independent agents: they never wrote or planned what they review.

`$ARGUMENTS`: empty = continue from wherever the round is; numbers = pin those issues into the next proposal;
`propose` = post a fresh proposal even if one is outstanding.

## State

- **Piles are labels:** `pile:ready` (known work), `pile:blocked` (waits on a ruling, an issue or a condition),
  `pile:yours` (only the owner can run it), `tracking` (in no pile: the Queue, trackers). Move with two edits, add
  first (`--add-label` then `--remove-label`); more than one pile label reads as blocked. **The ready query** (Pick
  and Build use it) returns the open `pile:ready` issues outside `tracking`; an item with a second pile label is
  skipped:

  ```bash
  gh issue list -R FaultMaven/faultmaven --state open --label pile:ready --limit 500 --json number,title,labels,createdAt \
    --jq 'map(select(any(.labels[]; .name == "tracking") | not))'
  ```
- **Every open issue outside `tracking` carries one priority label.** It is re-set by these definitions whenever the
  item moves between piles, is edited down, or its reach changes (a met condition, a merged change that narrows it, a
  reproduction recorded), unless the owner set it or a ruling states it. Every lowering is listed under *Priorities I
  set*, with the item's `**Reach:**` line:
  - `P1`: a security, tenancy or data-loss exposure (latent included), or a defect a user or operator hits in normal
    use (a wrong result, a 5xx, lost work), or an issue filed as a `main red` (by 4.6 or step 2's alert sweep). A
    wrong result covers an investigation conclusion or recommendation that is wrong or unsafe, when a simulator or
    benchmark run, or a replayed case, on `origin/main`, at the issue's cited commit (citing none, the `origin/main`
    commit at its creation) or later, shows it at least once and the issue records the runs made, how many showed it,
    and the commit (owner rulings, 2026-11-16); without that reproduction it is `P2` if reachable today and `P3` if latent, unless it
    is a security, tenancy or data-loss exposure. A deterministic engine defect, shown at `path:line` or by a unit
    test, needs no such run. This clause is not an exposure for *Pick*'s exposure lane. A run that calls a live model
    is made only on the owner's approval, asked per item under *Needs your call* with its expected cost. A `P0` label,
    if the owner uses one, is read as `P1`, ranked first;
  - `P2`: any other defect reachable today;
  - `P3`: everything else: latent shapes, cleanup, docs, test infrastructure, enhancements. The owner may raise
    any item, and a ruled feature takes the priority its ruling states (ask if it states none).
- **Every open issue outside `tracking`, `root-issue` and `root-candidate` carries one class label,** the only writer
  of its class. Design statements are `docs/architecture/**`, ADRs and `INV-*` rows; `CLAUDE.md`, `.claude/rules`,
  docstrings, comments and tests are not. Recurrence only says where to look:
  - `class:defect`, the default: the code breaks what the design states, or fails in normal use where no design
    intends it to. A defect filed now cites, at its `path:line`, a statement that determines the behaviour there (a Key
    Rules row, an `INV-*` row or a section-level sentence, never a principle's headline alone), or the observable
    failure (a crash, a 5xx, a wrong result), or, for a doc stale against correct code, that code;
  - `class:chore`: hygiene, test infrastructure, docs drift or an enhancement;
  - `class:design`, only by an owner ruling on a root: the issues on its `**Blocks:**` line and its stages.
- **Every open issue outside `tracking` carries one area label,** `area:<a>`, the component its fix touches (the one
  its root sits in, when it spans several). Sort sets a missing one; there is no default, so the first round after
  this change labels every open issue. The areas: `engine` (`core/investigation/`, `modules/agent/`), `knowledge`
  (`modules/knowledge/`, `infrastructure/knowledge/`, the KB pack and its ingestion), `llm` (`infrastructure/llm/`),
  `auth` (`modules/auth/`, `infrastructure/auth/`, tenancy, sessions, TLS, secrets), `case` (`modules/case/`, its
  routes included), `evidence` (`modules/evidence/`, `modules/preprocessing/`, `core/preprocessing/`), `api` (the
  shared HTTP layer: `api/`, middleware, the published contract), `observability` (metrics, tracing, health,
  logging), `platform` (`bootstrap/`, `config/`, `container/`, persistence and migrations, `cli/`, jobs, images), `ci`
  (`.github/`, test infrastructure, core's dependencies and advisories), `process` (`.claude/`, `CLAUDE.md`, docs
  drift with no code defect), `dashboard`, `copilot` (with `copilot-ui`), `website`, `slack-agent`, and `private` (an
  issue opening `**Repo: FaultMaven/<r>.**` for a private repo). A path decides first: the area whose listed
  directory holds the root's code point; a named concern (tenancy, metrics, …) decides only when no listed path
  holds it. A batch issue carries one area, and its lines inherit it. The area is a filter for finding work on a
  seam; it is not a pile, a class or a seam.
- **Roots.** A `root-candidate` is your question that a seam has a design flaw: in `pile:blocked` with
  `**Blocked on:** an owner ruling on its design change`, it carries the seam's `## Evidence — design check` (*Pick*).
  Only a `## Ruling` makes it a `root-issue` (relabel, add first) and sets its `**Blocks:**` line; roots merge or
  split only by ruling. A stage carries `design-stage`, `class:design`, its root's priority and the body line
  `**Stage of:** #<root>`.
- **An issue closes only for a reason:** it is fixed; it duplicates another issue; you verified its premise is dead
  (never an engine conclusion or recommendation, which closes only when fixed, as a duplicate, or by an owner ruling);
  it is a tracker whose tracked work has all closed; or an owner ruling closes it. Nothing closes an issue to lower
  the count: not age, not a timer, not silence.
- **A blocked item's body** has one line: `**Blocked on:** #N …`; `**Blocked on:** an owner ruling on …` (also for a
  pull or a PR closed unmerged, with the question that settles it); or
  `**Blocked on:** condition — <a check you can run>` (a future event too, e.g. "redis-py ≥ 8 is pinned").
- **Authorship is read from headings**, because you post with the owner's account. Your comments carry exactly one:
  on the Queue (the open, pinned `tracking` issue titled `Queue`; step 0 finds it) `## Round <N> — proposal`,
  `## Round <N> — result` or `## Note — <what>`; on issues and PRs `## Plan`, `## Review`, `## Delta`,
  `## Design critique`, `## Merge-ready`, `## Evidence`, `## Ruling`, `## Closed`, `## Pulled` or `## Delivered`. Any
  comment without one is the owner speaking. An answer the owner gives in session is transcribed, quoting them, under
  `## Owner, in session — <date>`, and is read as theirs.

## Where an item stands

Steps 1 and 4 take the first row matching an item's records. **Its PR** is the newest PR on its plan's branch (its
lead's, for a shared lane) whose body names it with a closing keyword or `Refs`, else the newest that names it (the
command lists them, newest last). `R` is the head in its PR's newest `## Review` or `## Delta`; `H`, the newest of
those and `## Merge-ready`. A **pull** is the newest `## Pulled` on the item, or on its PR when that comment closed
it; a **live ruling**, a `## Ruling` on the item after its newest plan and pull, and after its PR merged when it did.

```bash
set -o pipefail; gh pr list -R FaultMaven/faultmaven --state all --search "<n> in:body" --limit 1000 --json number,state,headRefName,body,createdAt \
  | jq --arg n <n> '[.[] | select(.body | test("(?i)\\b(close[sd]?|fix(e[sd])?|resolve[sd]?|refs):?[ \\t]+"
    + "((FaultMaven/faultmaven)?#|https://github\\.com/FaultMaven/faultmaven/issues/)" + $n + "\\b"))] | map(del(.body)) | sort_by(.createdAt)' || echo error
```

A PR in another FaultMaven repo names the item qualified; these are its candidates too:

```bash
gh search prs --owner FaultMaven --match body "FaultMaven/faultmaven#<n>" --limit 100 --json url,body | jq -r --arg n <n> '.[]
  | select(.body | test("(?i)\\b(close[sd]?|fix(e[sd])?|resolve[sd]?|refs):?[ \\t]+(FaultMaven/faultmaven#|https://github\\.com/FaultMaven/faultmaven/issues/)"
    + $n + "\\b")) | .url' | while read -r u; do gh pr view "$u" --json url,state,headRefName,createdAt; done
```

| # | the records show | next |
|---|---|---|
| 1 | its PR merged | at step 1: its merged head must be the head its newest `## Merge-ready` names, with no `## Pulled` after it; else file `PR #<p> merged at an unvouched head` (search first), naming `git log --oneline R..<merged head>`, or the whole PR when no `R` exists, in `pile:blocked` on an owner ruling on how to review them. At step 4, an open item whose PR merged since this round's proposal waits for step 1's edit-down and a new proposal; one whose PR merged before it reads on from row 11 |
| 2 | the item, or an item its PR closes, in `pile:blocked` with a `**Blocked on:** an owner ruling on …` line or with no `**Blocked on:**` line; and either that PR open, or a plan of the round being settled with no pull newer than it | that item's pull is unfinished: finish *To pull an item* for it from its first step not done |
| 3 | the item in `pile:blocked` | it waits on its blocker |
| 4 | its PR open, its newest `## Review` or `## Delta` clean or its findings waived by a live ruling, and a required check red because `main` is (a `main red` issue, step 4.6) or a service it needs is down; or a stage's PR with an `evidence` finding questioning the stage's own design and no live ruling since | waiting: leave it until that issue closes or the check passes when re-run (`gh run rerun <run-id> --failed`); then merge `main` in and go on at row 6 or 9. On the design finding: waiting on an owner ruling on its design, asked under *Needs your call*; never merge-ready until a live ruling sends it on (row 8 or 9) or rebuilds it (row 13) |
| 5 | its PR in the merge queue at a merge-ready's `H`, with none of row 6's triggers (`gh api graphql -f query='{repository(owner:"FaultMaven",name:"faultmaven"){pullRequest(number:<p>){isInMergeQueue timelineItems(last:5,itemTypes:[REMOVED_FROM_MERGE_QUEUE_EVENT]){nodes{... on RemovedFromMergeQueueEvent{createdAt reason}}}}}}'`) | leave it |
| 6 | its PR open after a merge-ready, and code after the merge-ready's head (the vouched-head check), an owner comment after the merge-ready, a conflict with `main`, a queue removal dated after it with the PR not back in the queue (row 5's query; quote its `reason`), or a red required check | refresh: merge `main` in, the change made (by the lane, by you for a conflict), a delta of what changed (step 4.5), CI, merge-ready again; a refresh with a `## Delta` after the merge-ready goes on at row 8 or 9, unless an owner comment, a conflict or a red check is newer than that delta. A `fixed` finding in that delta gets one fix commit and one delta; a `fixed` finding in that one pulls the item, a statement finding aside, once per PR (4.5). A red check the merge base also has makes it row 4, never a pull. A queue removal is not a code change when its `reason` is `failed_checks`; every failed test in the merge-group run is the test an open flake issue names, with the same assertion; that issue records an occurrence on a run without this PR's commits; and a re-run of that required check on `H` after the removal is green. Re-queuing past it is re-running past the flake, so 4.6's flake rule applies. When the flake's code is on this PR's seam, its fix in this PR is this row's refresh, not a re-queue. Otherwise, met while settling (step 1), the flake's fix is the first row of the next proposal's *Building*, outside its items. Then post merge-ready again at the same head, quoting the run and the `reason`; the owner re-queues, or you do under a merge authority transcribed that session (*Rules*). Once per PR: a second such removal waits until the flake fix's PR merges. Anything else is this row's refresh |
| 7 | its PR open after a merge-ready at `H` | merge-ready: carried under *Yours to run*; while an item it closes is in `pile:blocked` (other than one a stage's PR closes whose line is `**Blocked on:** #<root>` for that stage's root), it is not merge-ready and waits on that item's blocker |
| 8 | its PR open; its newest `## Review` or `## Delta` has a `fixed` finding neither landed nor waived by a live ruling | a pull trigger met since its newest live ruling, or ever when it has none, pulls it: the cap (a statement finding's one fix aside, once per PR) or size (step 4.5), or a `fixed` finding in the statement delta, or a `fixed` finding other than a statement finding, once per PR (4.5), in a re-entry delta (row 12) or in a refresh's second delta (row 6), or a stage's PR not converging (step 4), or a finding's fix past its bounds, or a `fixed` finding that would take it past them (*Filing what you find*). Else the fix commit, then a delta of the commits since `R` (row 12's, when its live ruling grants a re-entry) |
| 9 | its PR open; its newest `## Review` or `## Delta` is clean, or its findings are waived by a live ruling | the vouched-head check from `R` (step 4.6); code after `R` gets a delta first; then merge-ready, or row 7's wait while an item it closes is in `pile:blocked` |
| 10 | its PR open, no review | *Verify*, then the review (steps 4.3–4.4) |
| 11 | a `## Plan — round <N>` newer than any pull, live ruling and PR of the item, and no open PR | resume a lane on that plan, in the branch and worktree it names |
| 12 | a pull that closed its PR, which has not merged since, and a live ruling granting one more fix and delta, an exception commit or a merge as is | re-entry: `gh pr reopen` it. A merge as is waives its outstanding findings, each filed as an issue: row 9. Else the lane adds one commit on its branch, and a delta of only that commit, outside the cap, where a `fixed` finding pulls it again, a statement finding aside, once per PR (4.5) |
| 13 | a live ruling implying other work (a re-plan, a build at a new estimate) | rebuild: a plan for this round (step 4.1, with a critique when 4.1 calls for one) on a new branch, with its own review and PR; a closed PR stays closed |
| 14 | none of the above | new: step 4.1 |

## 0. Locate the round

Find the newest proposal or result across the two newest `Queue` issues, which this prints oldest first, so a rotation
loses no round; the last it prints, the open one, is the Queue you post to:
`gh issue list -R FaultMaven/faultmaven --label tracking --state all --search 'Queue in:title' --limit 100 --json number,title --jq '[.[] | select(.title == "Queue") | .number] | sort | .[-2:][]'`

| newest | then |
|---|---|
| none or a result | step 1 |
| a proposal with an owner comment after it | step 3 |
| a proposal, no owner comment, but a lane PR (branch `fix/<n>-<slug>`, step 4.1) for one of its items opened after it | approved out of band: post a `## Note`, then step 4 |
| a proposal, no owner comment, no lane PR | stop and say what it waits for; do not re-propose |

## 1. Settle the last round

1. **Each PR the last result named,** and each item it carries: do what its row in *Where an item stands* says.
   Rows 1–7 settle it, as does a closed PR (step 1.2 places its item). On rows 8–10, a PR with a `## Delta` after its
   merge-ready, or reported waiting last round, goes on at its row; else a build was interrupted: report and stop.
2. **Each issue row**, taking the first that matches: **closed**, nothing to do; **open with its PR merged**, close it
   if everything it asked for is delivered, else edit it down to the remainder, title and body; **`pulled`, or its PR
   closed unmerged**, `pile:blocked` with `**Blocked on:** an owner ruling on …` naming what stopped it, unless an
   owner ruling recorded since then places it or it is a finding's fix pulled at its bounds or at its first fix delta
   (*Filing what you find*), which stays in `pile:ready`.

## 2. Propose

**The health block** runs first, and again before posting with `lanes`, `xl` and `held` set; the proposal opens with its output,
verbatim. A stop, fixed before posting: any `unclassified` or `multi`; an `open by area` count of `none` or `multi`;
a `condition met, still blocked` item; a design check
due while fewer than two ran since the last proposal; when the round dispatches, fewer roots picked than offered, or
a higher-priority root skipped for a lower one (each less any stage on an open PR's seam, a lane a `main red`, a flake's
fix, the `P1` exposure lane or the P3 batch took, a root the agent-count limit leaves waiting, or a migration round), more stages
picked than the design cap, or a stage with no root; a `P3` stage picked, or a `P3` item leading a lane, while `hl` is above 0; a finding its root neither lists nor names; `slot: round unknown`. While `in flight` is past either limit (seven open PRs by this account in `faultmaven`,
or naming a core issue; three pulled items awaiting a ruling), nothing new but a flake's fix (4.6) is dispatched: the
round finishes, settles or asks instead. Labels not yet in use read as empty. The output names a PR only in a public
repo:

```bash
R=FaultMaven/faultmaven; lanes="<the lead issue of each lane and each **Next** item you pick>"; xl="<the lanes this round gives a main red, a flake's fix and the P1 exposure lane>"; held="<the ready P0–P2 items no lane can take this round (on an open PR's or a root-candidate's seam) and those sharing a picked lane>"; now=$(date -u +%s)
# gathered data that can grow reaches jq through files in $tmp (--slurpfile), never as an argument: Linux caps one argument at 128 KiB
tmp=$(mktemp -d) || { echo "health: no temp dir (a stop)"; exit 1; }; trap "rm -rf -- $(printf %q "$tmp")" EXIT
ago() { date -u -d "@$((now - $1 * 86400))" +%FT%TZ; }; lines() { gh api "repos/$R/issues/$1/comments" --paginate --jq '.[] | "\(.created_at) \(.body | split("\n")[0])"'; }
# the newest two Queues, oldest first, so a rotated Queue still reads the round, the last proposal and the earlier counts
q=$(gh issue list -R $R --label tracking --state all --search 'Queue in:title' --limit 100 --json number,title \
  --jq '[.[] | select(.title == "Queue") | .number] | sort | .[-2:][]')
qc=$(for n in $q; do gh api "repos/$R/issues/$n/comments" --paginate --jq '[.[] | select(.body | test("^## Round [0-9]+ — (proposal|result)"))
  | {t: .created_at, p: (.body | test("^## Round [0-9]+ — proposal")), b: .body}]' || echo false; done | jq -s add)
since=$(jq -r 'map(select(.p)) | last.t' <<<"$qc"); r2=$(jq -r 'map(select(.p | not)) | .[-2].t // "none"' <<<"$qc")
open=$(gh issue list -R $R --state open --limit 1000 --json number,labels,body,createdAt)
pub=$(gh repo list FaultMaven --visibility public --limit 200 --json name --jq 'map(.name)')
cls='def has($l): any(.labels[]; .name | IN($l[])); def free: has(["tracking", "root-issue", "root-candidate"]) | not;
  def cls: [.labels[].name | select(startswith("class:"))] | if length > 1 then "multi" else first // "none" end;
  def area: [.labels[].name | select(startswith("area:"))] | if length > 1 then "multi" else first // "none" end;
  def ready: [.labels[].name | select(startswith("pile:"))] == ["pile:ready"]; def kw: "(?i)\\b(close[sd]?|fix(e[sd])?|resolve[sd]?|refs):?[ \\t]+";
  def by($u): map(cls | ltrimstr("class:") | sub("^none$"; $u)) | group_by(.) | map("\(.[0]) \(length)") | join(" · ");
  def core($c): "(" + (if $c then "(FaultMaven/faultmaven)?#" else "FaultMaven/faultmaven#" end) + "|https://github\\.com/FaultMaven/faultmaven/issues/)";
  def refs($r): any($prs[]; . as $x | .body | test(kw + core($x.c) + "\($r)\\b"));
  def stage: (.body | capture("\\*\\*Stage of:\\*\\* (FaultMaven/faultmaven)?#(?<r>[0-9]+)").r) // "?";
  def pk: [.labels[].name | select(IN("P0", "P1", "P2", "P3"))] | sort | first // "";'
# open PRs by this account in faultmaven, or naming a core issue (the PRs this procedure opened)
prs=$(gh search prs --owner FaultMaven --state open --author @me --limit 200 --json repository,number,createdAt,body \
  | jq "$cls"'[.[] | . + {c: (.repository.name == "faultmaven")} | select(.c or (.body | test(kw + core(false) + "[0-9]")))]' | tee "$tmp/prs")
jq -r "$cls"'[.[] | select(free)] | "open by class: \(by("unclassified"))"' <<<"$open"
jq -r "$cls"'[.[] | select(has(["tracking"]) | not)] | "open by area: \(map(area | ltrimstr("area:")) | group_by(.) | map("\(.[0]) \(length)") | join(" · "))"' <<<"$open"
due=; ran=0; for n in $(jq -r "$cls"'.[] | select(has(["root-candidate"])) | .number' <<<"$open"); do
  c=$(lines "$n" | grep ' ## Evidence — design check') || { due+="#$n "; continue; }
  [ "$(cut -d' ' -f1 <<<"$c" | sort | tail -1)" \> "$since" ] && ran=$((ran + 1)); done
echo "design checks due, not run: ${due:-none} · run since the last proposal: $ran"
# ready P0-P2 defects no open PR carries (hp): while any exist, the lanes design leaves take the defect order. And the
# ready P0-P2 work a lane can take (hq): those defects, the ready P0-P2 chores, and one per root with a ready P0-P2
# stage (its own label, else its root's) and no stage PR open; less what this round's lanes pick and what it holds (hl). While hl
# is above 0, no P3 item leads a lane (Pick)
read -r hp hq hl <<<"$(jq -r --slurpfile prs "$tmp/prs" --arg lanes "$lanes" --arg held "$held" '($prs[0] // error("prs unread")) as $prs | '"$cls"'. as $o | def p02: IN("P0", "P1", "P2");
  def rk: . as $s | (pk | select(. != "")) // ([$o[] | select((.number | tostring) == ($s | stage)) | pk | select(. != "")][0] // "P3");
  ($lanes + " " + $held | [scan("[0-9]+")]) as $l
  | [.[] | select(free and ready and has(["class:defect", "class:chore"]) and (pk | p02) and (refs(.number) | not))] as $d
  | [.[] | select(has(["design-stage"]) and ready and stage != "?" and (rk | p02) and (refs(.number) | not)
      and (refs(stage) | not)) | {n: (.number | tostring), r: stage}] as $s
  | ($d | map(select(has(["class:defect"]))) | length) as $hp | (($d | length) + ($s | map(.r) | unique | length)) as $hq
  | (($d | map(select(.number | tostring | IN($l[]))) | length) + ($s | map(select(.n | IN($l[])) | .r) | unique | length)) as $pick
  | "\($hp) \($hq) \([$hq - $pick, 0] | max)"' <<<"$open")"
[ -n "$hl" ] || { echo "ready P0–P2 counts: unreadable (a stop)"; hp=0; hq=1; hl=1; }
echo "ready P0–P2 work a lane can take: $hq, left after this round's lanes: $hl (P3 leads no lane while above 0)"
u=$(for n in $(jq -r "$cls"'.[] | select(has(["pile:blocked"]) and (.body | test("\\*\\*Blocked on:\\*\\* an owner ruling"))) | .number' <<<"$open"); do
  l=$(lines "$n"); grep -q ' ## Pulled' <<<"$l" && printf '#%s ' "$n"; done); np=$(wc -w <<<"$u"); na=$(jq length <<<"$prs")
cu=; cm=; for n in $(jq -r "$cls"'.[] | select(free and has(["pile:blocked"]) and (.body | test("\\*\\*Blocked on:\\*\\* condition"))) | .number' <<<"$open"); do
  h=$(lines "$n" | tr -d '\r' | grep -E '^[^ ]+ ## Evidence — condition: (met|not met)$' | tail -1)
  { [ -n "$h" ] && [ "${h%% *}" \> "$(ago 14)" ]; } || cu+="#$n "
  [[ "$h" == *": met" ]] && cm+="#$n "; done
echo "conditions not checked in 14 days: ${cu:-none} · condition met, still blocked: ${cm:-none}"
# the round this proposal opens: one past the newest result, else unknown (a stop); every third, and the one after
# a proposal with a Health line beginning `P3 batch owed`, is a P3-batch round, unless a ready P0-P2 item exists (Pick)
rn=$(jq '[.[]? | select(.p | not) | .b | capture("^## Round (?<n>[0-9]+)").n | tonumber] | max // empty | . + 1' <<<"$qc" 2>/dev/null)
ow=$(jq -r 'map(select(.p)) | last.b // "" | test("(?m)^[-*• ]*P3 batch owed\\b")' <<<"$qc" 2>/dev/null)
bt=false; [ -n "$rn" ] && [ "$hl" -eq 0 ] && { [ $((rn % 3)) -eq 0 ] || { [ $((rn % 3)) -eq 1 ] && [ "$ow" = true ]; }; } && bt=true
# the lanes ahead of design: a main red, a flake's fix, the P1 exposure lane; anything but a count reads 0
case "$xl" in 0|1|2|3|4) ;; *) xl=0;; esac
dl=$(jq -r --slurpfile prs "$tmp/prs" --arg lanes "$lanes" --argjson hp "$hp" --argjson hl "$hl" --argjson bt "$bt" --argjson xl "$xl" --argjson lim "$([ "$na" -gt 7 ] || [ "$np" -gt 3 ] && echo true || echo false)" '($prs[0] // error("prs unread")) as $prs | '"$cls"'
  . as $o | [.[] | select(has(["design-stage"]) and ready) | . as $s | {n: .number, r: stage, c: .createdAt,
    k: ((pk | select(. != "")) // ([$o[] | select((.number | tostring) == ($s | stage)) | pk | select(. != "")][0] // "P3"))}]
  | sort_by(.k, .c) as $all
  | [$all[] | select(.r != "?" and ((refs(.n) or refs(.r)) | not) and ($hl == 0 or .k != "P3"))] as $a
  | ($a | group_by(.r) | map({r: .[0].r, k: (map(.k) | min)}) | sort_by(.k)) as $ranked
  | [$all[] | select(.n | tostring | IN($lanes | scan("[0-9]+")))] as $p | ($p | map(.r) | unique) as $pr
  | (if $lim then 0 else [($ranked | length), (if $bt then [2, 3 - $xl] | min elif $hp > 0 then 3 - $xl else 4 - $xl end | [., 0] | max)] | min end) as $k
  | ($p | map(.k) | max // "P0") as $worst
  | [$ranked[] | select((.r | IN($pr[]) | not) and .k < $worst) | .r] as $skip
  | "design lanes: roots picked \([$ranked[] | select(.r | IN($pr[]))] | length) of \($k) offered, stages picked \($p | length) (design cap \((if $bt then [2, 3 - $xl] | min elif $hp > 0 then 3 - $xl else 4 - $xl end | [., 0] | max)), xl \($xl)),"
  + " higher-priority roots skipped: \($skip | map("#\(.)") | join(" ") | if . == "" then "none" end), stages with no root: \($all
    | map(select(.r == "?") | "#\(.n)") | join(" ") | if . == "" then "none" end), roots with two: \($p
    | map(select(.r != "?")) | group_by(.r) | map(select(length > 1) | "#\(.[0].r)") | join(" ") | if . == "" then "none" end), P3 stages picked while P0–P2 ready: \($p
    | map(select($hl > 0 and .k == "P3") | "#\(.n)") | join(" ") | if . == "" then "none" end)"
  + " (actionable, by priority: \($a | map("#\(.n) of #\(.r) (\(.k))") | join(", ") | if . == "" then "none" end))"' <<<"$open")
echo "$dl"
if [ -z "$rn" ]; then echo "slot: round unknown"; else b=; $bt && b="P3 batch (round $rn); then: "
jq -r --arg b "$b" --slurpfile prs "$tmp/prs" --argjson hp "$hp" --argjson hl "$hl" '($prs[0] // error("prs unread")) as $prs | '"$cls"'[.[] | select(free and ready and (refs(.number) | not)
  and (has(["class:chore", "class:design", "design-stage"]) | not))
  | . + {k: (pk | if . == "" then "P3" else . end)}
  | . + {r: (if .k == "P0" then 0 elif .k == "P1" then 1 elif .k == "P2" and (now - (.createdAt | fromdate)) > 1814400 then 2
    elif .k == "P2" then 3 else 4 end)}]
  | [.[] | select($hl == 0 or (.k | IN("P0", "P1", "P2")))] | sort_by(.r, .createdAt) | map("#\(.number)")
  | "slot: \($b)\(if $hp > 0 then "defects" else "ordinary" end): \(.[0:10] | join(" ") | if . != "" then . elif $hl > 0 then "none; P3 waits while ready P0–P2 work remains" else "none, the ordinary order" end)\(if length > 10 then " (+\(length - 10) more)" else "" end)"' <<<"$open"; fi
roots=$(jq "$cls"'[.[] | select(has(["root-issue", "root-candidate"])) | {n: .number, b: [.body | scan("(?m)^\\*\\*Blocks:\\*\\*.*") | gsub("\\([^)]*\\)"; "") | scan("#([0-9]+)")[0] | tonumber]}]' <<<"$open")
off=$(gh issue list -R $R --state all --search "created:>=$since \"Found while working on\" in:body" --limit 300 --json number,body \
  --jq '.[] | "\(.number) \(.body | [scan("Found while working on #([0-9]+)")[0]] | first // "")"' | while read -r f m; do
  [ -n "$m" ] || continue; up=$(gh api "repos/$R/issues/$m" --jq .body | grep -oP '\*\*(Blocked on|Stage of):\*\* (FaultMaven/faultmaven)?#\K[0-9]+' | paste -sd,)
  for r in $(jq -r --argjson f "$f" --argjson m "$m" --argjson up "[$up]" '.[] | select(.n == $m or (.b | index($m)) or (.n | IN($up[])))
    | select(.b | index($f) | not) | .n' <<<"$roots"); do
    t=$(jq -r --argjson r "$r" '.[] | select(.number == $r) | .body' <<<"$open"; gh api "repos/$R/issues/$r/comments" --paginate --jq '.[].body')
    grep -qi "filed as #$f\b" <<<"$t" || printf '#%s (root #%s) ' "$f" "$r"
  done; done); echo "findings on an open root's seam it neither lists nor names: ${off:-none}"
o=$(gh issue list -R $R --state all --search "created:>=$(ago 14 | cut -c1-10)" --limit 1000 --json labels | tee "$tmp/o")
c=$(gh issue list -R $R --state closed --search "closed:>=$(ago 14 | cut -c1-10)" --limit 1000 --json labels | tee "$tmp/c")
jq -rn --slurpfile o "$tmp/o" --slurpfile c "$tmp/c" '$o[0] as $o | $c[0] as $c | '"$cls"'"14 days: opened \($o | length) (\($o | by("unlabelled"))) · closed \($c | length) (\($c | by("unlabelled")))
  · ratio \(if ($c | length) > 0 then ($o | length) / ($c | length) * 100 | round / 100 else "n/a" end)"' | tr -s '\n ' ' '; echo
jq -r --slurpfile prs "$tmp/prs" '($prs[0] // error("prs unread")) as $prs | '"$cls"'[.[] | select(free and ready and has(["class:defect"]) and has(["P2"]) and (refs(.number) | not)
  and (now - (.createdAt | fromdate)) > 1814400)] | "aged ready P2 defects (over 21 days): \(length) (target 0)\(if length > 0 then ": " + (map("#\(.number)") | join(" ")) else "" end)"' <<<"$open"
jq -rn --slurpfile o "$tmp/o" --slurpfile c "$tmp/c" '[$o[0], $c[0]] | map([.[] | select(any(.labels[]; .name == "P3"))] | length)
  | "P3 14 days: opened \(.[0]) · closed \(.[1]) · net \(.[0] - .[1]) (target 0 or below)"'
jq -r 'map(select(.p) | .b) | "open at the last four: \(
  map([scan("(?m)^open ([0-9]+) \\(")[0]] | last) | map(select(.)) | .[-4:] | join(" → "))"' <<<"$qc"
jq -r "$cls"'def med: sort | if length == 0 then "none" else .[length / 2 | floor] end; [.[] | select(free)
  | {p: ([.labels[].name | select(IN("P0", "P1", "P2"))] | first // "" | sub("P0"; "P1")), d: ((now - (.createdAt | fromdate)) / 86400 | floor)}]
  | "median age in days: P1 \(map(select(.p == "P1") | .d) | med) · P2 \(map(select(.p == "P2") | .d) | med)"' <<<"$open"
jq -r --slurpfile prs "$tmp/prs" --arg due "$due" '($prs[0] // error("prs unread")) as $prs | '"$cls"'"roots: candidates \(map(select(has(["root-candidate"]))) | length) (check due \($due
  | [scan("[0-9]+")] | length)) · ruled \([.[] | select(has(["root-issue"])) | .number] | "\(length) (stage PR open \(map(select(refs(.))) | length))")"' <<<"$open"
echo "in flight: open PRs by this account in faultmaven, or naming a core issue, $na of 7 · pulled, awaiting a ruling $np of 3 (${u:-none})"
jq -r --arg t "$r2" --argjson pub "$pub" '[.[] | select($t != "none" and .createdAt < $t)] | (map(select(.repository.name | IN($pub[])) | "\(.repository.name)#\(.number)"))
  as $n | "open across two results: \($n | join(" ") | if . == "" then "none" end)\(if length > ($n | length) then " + \(length - ($n | length)) private" else "" end)"' <<<"$prs"
mp=$(gh pr list -R $R --state merged --search "merged:>=$since" --limit 300 --json body | tee "$tmp/mp")
jq -r --slurpfile mp "$tmp/mp" '$mp[0] as $mp | '"$cls"'[$mp[].body | scan("(?i)\\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?[ \\t]+#([0-9]+)")[0] | tonumber] as $m
  | [.[] | select(free and (.number | IN($m[]))) | "#\(.number)"] | "closable, closed by a PR merged since the last proposal: \(join(" ") | if . == "" then "none" end)"' <<<"$open"
echo "since the last proposal: merged $(jq length <<<"$mp") · PRs opened $(gh pr list -R $R --state all --search "created:>=$since" --limit 300 --json number --jq length)"
rm -rf -- "$tmp"; trap - EXIT
```

1. **Sort.**
   - Give every open issue that lacks a pile, priority, class or area label the missing one(s) (*State*), oldest first. Skip `tracking`, `root-issue` and `root-candidate` for the class. The
     default is a label, not a verdict: a chore is relabelled when the item is next read. The area has no default
     (*State*); a missing `area:` label is created first (`gh label create area:<a>`).
   - Move to ready any blocked item whose blocking issue has closed or whose condition holds. Run each condition you
     can and post the result as `## Evidence — condition: met` or `## Evidence — condition: not met`, with the command
     and its output; an owner comment saying it is met counts, and you re-run the check when you can. The health
     block's `conditions not checked in 14 days` line lists the rest: each is run, or carried to *Needs your call*.
   - **The closable sweep:** close each issue the `closable` line lists whose PR delivered it all (else edit it down
     to the remainder), each duplicate, each dead premise (reproduced as in step 4.2), and each tracker whose tracked
     work has all closed; never by age. The count goes on the scorecard.
   - Run `.venv/bin/python scripts/security_alert_sweep.py`. Put each `untracked` group's alert URLs on a body line
     starting `**Alerts:**` in the open core issue covering it, or file one per root opening `**Repo: FaultMaven/<r>.**`
     then that line, verified by the alert page and manifest. Anything written about a private repo's alert names only
     its URL, kind and count. Raise secret-scanning alerts with the owner in session, never in writing. Report the
     non-secret `unknown`/`unavailable` lines in the proposal. A failing `scheduled audit:` line is placed as well:
     read its newest scheduled run. An advisory against `main` is that repo's `main red`: added to the `**Alerts:**`
     line of the open issue covering it, else filed as 4.6 files one, opening `**Repo: FaultMaven/<r>.**` outside
     core. Any other failing line, and a stopped or missing schedule, is reported in the proposal with what it needs.
     Dismiss nothing without the owner's ruling on the issue.
2. **Pick.**
   - **The design pass** gives one row per open `root-issue` and `root-candidate`: its design statement, level,
     principle, design change, open count (its `**Blocks:**` issues and stages) and state (check due, ruling due,
     pins due, building, waiting). Plus a **look row** per seam worked since the last proposal (a merged or open PR in
     that window) whose review, plan or triage filed a finding: its **chain** (the defects fixed and still
     open on it, by number) and open count say only where to look, and its only output is a design check, never a
     per-defect pick.
   - **A design check** quotes the design statement (*State*) that is silent or wrong on a decision the system needs
     (ownership, source of truth, data lifecycle, turn order, execution bounds, failure semantics, a trust boundary),
     so that code built exactly to it would fail observably for a user or operator; a detail any reasonable
     implementation of the stated design satisfies is not a gap. It names the **level** (the system: a rule every part
     must keep; or one part's design), the **principle** in `architectural-design-principles.md` it falls under or the
     one that is missing (two parts' gaps under one missing rule are one system-level flaw), every part of the system
     the concern touches, and the **design change**: the issues it absorbs, and its proposed stages, each with its
     budget, the issues it delivers and its **pins** (what its PR is verified against), so a ruling can adopt them in
     one word. The change is critiqued first under `## Design critique`. Run at most two a round, one per seam, those
     the owner ordered first, before the proposal. A flaw is posted as `## Evidence — design check` on the seam's
     `root-candidate` (filed, search first, if none is open), a *Needs your call* question; a candidate under a
     principle another root covers is proposed for merge with it. "None" is posted on an open candidate as
     `## Evidence — design check: none`, recommending a ruling of no design flaw, else in the look row; either way
     citing the statement each defect breaks.
   - **Rulings carry the state.** A ruling that orders a design check files its seam's candidate, the check due. A
     ruling that freezes a seam, or rules its design change, makes its candidate a `root-issue` and lists exactly the
     issues it blocks on the `**Blocks:**` line; they take `class:design` and get no per-defect fixes, because its
     stages deliver them. Each listed issue that no open PR carries and that is not already in `pile:blocked` moves
     there with `**Blocked on:** #<root>`; one an open PR carries stays with that PR; one already blocked keeps its
     line. When a listed issue's own blocker clears while the root issue is open, by Sort or by a ruling, its line
     becomes `**Blocked on:** #<root>`. While the root issue is open, no issue on its `**Blocks:**` line gets a new plan
     beyond the stages a ruling sets, and an open PR on one finishes by its row in *Where an item stands*. A ruling on
     the design change lists its stages, each filed as a `design-stage` issue with its budget, the issues it delivers
     and its pins. The first stage is the `docs/architecture/` amendment (the principle text and its enforcement row),
     merged before any code stage; a root ruled before 2026-11-09 keeps its existing code stages, which are exempt from
     the docs stage coming first and take their pins at their next ruling. A stage ruled without pins is filed in `pile:blocked` with `**Blocked on:** an
     owner ruling on its pins`. The root issue then stays in `pile:blocked` with `**Blocked on:** condition — its last
     stage's PR has merged`. A stage's PR closes only the issues it delivers (another it delivers is a change to the
     list) and says `Refs #<root>`; when the last stage's PR merges, close the root issue under `## Closed`, citing
     the stages and filing each `## Evidence` finding no stage delivered as an issue, or declining it with the
     reason. That list places them, as step 3 places any ruled issue. A ruling of no design flaw, or one that
     declines the design change, closes the root or candidate and lists where its issues go; its `## Closed` comment
     files each `## Evidence` finding on it as an issue, or declines it with the reason. Every change to a root issue's
     `**Blocks:**` line or a stage's list is a ruling, except a finding added under *Filing what you find*.
   - From `pile:ready` only, in up to four lanes (the health block's `design lanes` and `slot` lines). A `main red`
     (4.6) and a flake's fix go first, ahead of any lane below; then at most one lane for a ready `P1` defect that is a
     security, tenancy or data-loss exposure reachable today, named under *Health* (owner ruling, 2026-11-13).
     - **Design first** (owner ruling, 2026-11-13: "the specific fixes must placed under a sound design. design is like
       a container while the fixes live inside this container"). Design lanes take the next stage of each ruled root
       with no stage PR open, before any defect lane (in a P3-batch round, after the batch's lane): roots by
       priority, `P1` first, and within a priority in the order the owner last approved. The design cap (the stages
       this round dispatches, **Next** included; stage PRs carried from earlier rounds do not count) leaves room for
       the lanes ahead of design: a `main red`, a flake's fix and the `P1` exposure lane, `xl` lanes in all (the
       health block's input). In a P3-batch round it is the smaller of 2 and `3 - xl`, the batch taking one lane
       (owner ruling, 2026-11-15: "Design cap 2 that round"). In any other round, while any ready `P0`–`P2` defect
       exists, it is `3 - xl`, so one lane keeps the defect order (owner ruling, 2026-11-15: "Reserve it: design cap
       2"); with none, it is `4 - xl` (owner ruling, 2026-11-13). It is never below 0. The
       health block offers one lane per root with a ready stage, up to the design cap (the second run's `lanes` lists the **Next** stages too), ranked by the stages' priority (its own label, else its root's); within a priority the proposal follows the owner's last approved order. Design lanes are offered down to the number
       the round's agent-count limit admits, highest-ranked roots first, and the proposal says which root waited.
     - **A root's second stage** takes a lane only after every offered root has one, within the design cap, and only when the
       two stages are independent: on different seams, neither's pins needing the other's merge, and neither the docs
       stage of a root whose docs stage has not merged. The block does not offer it (a root with a stage PR open offers
       none); the proposal adds it to `lanes` by hand, the block counts it in `stages picked`, and its *Building* row
       says why.
     - **Fixes wait for a questioned design** (owner ruling, 2026-11-13): a defect on an open `root-candidate`'s seam is
       not picked until its design check is ruled, a `P1` excepted. A ruled root already holds the issues on its
       **Blocks:** line.
     - **The lanes design leaves,** while any ready `P0`, `P1` or `P2` defect exists (the health block counts them:
       `class:defect`, no open PR carrying it), take the **defect order** (not on an open PR's seam): `P0`, then `P1`,
       then each `P2` older than 21 days (aged, by its creation date; its label stays `P2`; owner ruling, 2026-11-15),
       then the other `P2`s, oldest first within each, defects on one seam sharing a lane. A chore or a `P3` item leads
       no such lane; a `P3` one goes in the P3 batch, when one runs.
     - **Next** items follow the lanes' order in every round: design stages first, within the design cap, then the
       defect order while a ready `P0`–`P2` defect exists, else the ordinary order. A P3 batch is never a Next item. A
       finding's fix (*Filing what you find*) is dispatched once no `P1` **Next** item step 4 admits waits, ahead of
       the `P2` and `P3` ones still waiting, design stages included (a stage's priority is its own label, else its
       root's) (owner ruling, 2026-11-30).
     - **Otherwise,** the lanes design leaves follow the ordinary order.
     - **`P1` and `P2` before `P3`** (owner ruling, 2026-11-19: "making the system sound and robust is [the primary
       goal] … so P1 and P2 should be resolved before P3"). A `P3` item leads only a lane no ready `P0`–`P2` item can
       take. While any is left unpicked (the health block's `hl`: the ready `P0`–`P2` defects and chores no open PR
       carries, and one per root with a ready `P0`–`P2` stage (its own label, else its root's) and no stage PR open,
       less what this round's lanes pick and what the block's `held` input names: each item on an open PR's or a
       `root-candidate`'s seam, which no lane can take, and each sharing a picked lane, listed in the proposal),
       no round is a P3-batch round, no batch is owed, no `P3` stage is
       offered a design lane, and neither the `slot` line, the ordinary order nor a **Next** item reaches `P3`. A `P3`
       item on a picked lane's seam still shares that lane. This suspends the P3-batch ruling below while `hl` is above
       0, so `P3` work waits; the `P3 14 days` net is expected to rise meanwhile.
     - **The P3 batch** (owner ruling, 2026-11-15; suspended while `hl` is above 0, by the rule above): every round whose number is divisible by 3 is a P3-batch round, and
       so is the round after one whose proposal has a *Health* line beginning `P3 batch owed`. A debt is owed once and
       does not stack: unpaid, it waits for the next third round. One lane, after a `main red`, a flake's fix and the
       exposure lane and before design, takes a P3 batch. Count each
       ready `P3` issue that is not a batch issue, and each unchecked line of a `P3` batch issue, defects and chores
       alike, leaving out any that takes its own lane (a security boundary or storage), any on a root's `**Blocks:**`
       line, and any on the seam of an open PR, of an open `root-candidate` or of a lane this round picks. The area with
       the most counted work is the pool (on a tie, the one whose oldest counted item is oldest); the plan names one
       seam in it, the component the fixes touch, and takes the counted items on that seam within the round's size
       limits, planned and reviewed as one item and counted as one. A batch the round cannot run (a migration round, `in
       flight` past a limit, no lane left, or no counted work) is owed to the next round: the proposal's *Health* has
       one line beginning `P3 batch owed`, with the reason. A round that ready `P0`–`P2` items keep from being a
       P3-batch round owes nothing.
     - **The ordinary order:** `P1`, the aged `P2`s, the other `P2`s, `P3`, oldest first within each, a chore after
       the defects of its priority; while `hl` is above 0 it stops at `P2`.

     The `slot` line lists the first ten picks for the lanes design leaves: the ready `P0`–`P2` defects in the
     defect order while any exist, else the defects of the ordinary order (its chores are not listed: read them from
     the ready query), after `P3 batch (round <N>); then:` in a P3-batch round.
     Skip an item that an open PR from an earlier round still carries (its PR, *Where an item stands*), and any item
     on that PR's seam until it merges.
   - Items on one seam share a lane and a PR.
   - Size the round by review effort: at most 10 items and 4 lanes, plus up to 3 **Next** items the approval also
     covers, none a migration; a flake's fix (4.6) or a finding's fix (*Filing what you find*) takes a lane but is not
     an item. An item touching a security boundary (authentication, authorization, tenancy, secrets, TLS, or the
     validation of untrusted input) or storage (a schema, a migration, or how persisted data is written or deleted)
     takes its own lane and PR; a migration is alone in its round, with no Next items. The proposal states the round's
     expected agent count (lanes, reviews, deltas, critiques), at most about 16; at most four reviews or critiques run
     at once. A usage-limit stop is reported in the result, and the next round is sized down.
3. **Check premises.** `git fetch origin main`, then confirm each picked item's code points still show the defect. An
   item whose premise looks dead is built as a **verification** item (step 4), which never closes an engine conclusion
   or recommendation for not reproducing. This is a first look only; the full triage is the plan's (4.1).
4. **Post the proposal**, then stop. Build nothing that has an open question.

   ```
   ## Round <N> — proposal
   ### Health (the health block's output, verbatim)
   ### Design pass (per root: statement · level · principle · design change · open count · state; look rows: chain · counts · check)
   ### Building
   | # | P | class | root (one line) | done when (observable behaviour) | size (product / test lines, est.) |
   ### Next (same columns; each starts when a lane's PR is merge-ready or pulled, or its item closes, after any flake's fix, and a `P2` or `P3` one, once no `P1` one step 4 admits waits, after any finding's fix)
   ### Needs your call
   At most five, ranked: question · options · recommendation · what it unblocks. First any unanswered for two rounds;
   then, while the `pulled` count is past its limit, the oldest pulls, as many as bring it down to the limit; then
   design rulings due. Other items awaiting a ruling: numbers.
   Every condition you could not check: what checking it needs; you run it, re-rule, or close the item.
   ### Open across two results (each PR with its blocker; a private repo's by count only)
   ### Priorities I set (change any)
   ### Yours to run
   ### Settled from last round
   ### Scorecard
   open <n> (P1 <a> · P2 <b> · P3 <c> · blocked <d>) · alerts: <the sweep's `queue:` line>, filed <f> · last round: merged <m> per <l> lanes, closed <x> (sweep <k>), filed <y> (design evidence <g>, defects <h>, chores <j>)
   ```

   The health lines carry the rest of the scorecard. Its targets (`aged ready P2 defects` at 0, the `P3 14 days` net
   at or below 0) are read, never managed: an item leaves a count only for a reason these rules give, and the
   proposal lists under *Health* each item that left the aged-`P2` count without a merged fix, found by comparing that
   line with the newest proposal's.

## 3. Take the answers

Record each ruling on its own issue under `## Ruling`, then place the issue: ready when it implies work (the ruling is
its spec, with its priority), blocked with a `condition —` line when it defers, closed, quoting it, when it implies
none, and yours when only the owner can run it. If you cannot tell where a ruling places the issue, that is the next
question; unanswered questions stay where they are.

## 4. Build

Dispatch only approved items that the ready query returns with a single pile label, and, when a lane's PR is
merge-ready or pulled or its item closes, a flake's fix (4.6) first, then a finding's fix (*Filing what you find*)
while no `P1` **Next** item this sentence admits waits (a stage's priority is its own label, else its root's), then
the first **Next** item not on any open PR's seam, a design stage only within Pick's design cap, else the next
**Next** item (a refresh waits for a free lane), and nothing new but a flake's fix while the health block's `in
flight` line is past a limit. Each starts at its row in *Where an item stands*; one whose plan (newer than any pull)
says `Shares lane with #<lead>`, at its lead's. A design stage's PR open at two consecutive results, neither merged
nor merge-ready at either and not waiting at row 4 at the second, has not converged: it is pulled with a re-plan into
smaller sub-stages (4.1) recommended, never given more fix rounds.

1. **Plan** it yourself on `origin/main`, posted on the issue as `## Plan — round <N>` (for an engine conclusion or
   recommendation that does not reproduce, only its triage is posted, as `## Evidence — triage` with the runs made and
   the `origin/main` commit, never as a plan). Items sharing a seam name their lead as `Shares lane with #<lead>`. The
   plan covers:
   - **the triage,** done first. The issue is a report, not a spec: its description, code points, diagnosis, proposed
     fix, done-when, priority and class may be inaccurate or obsolete, so none is taken as given. Reproduce the defect
     on `origin/main` (or show it at `path:line`); a reproduction needing a live run the owner has not approved pulls
     the item with that cost question, never run or asked mid-build; check each claim the issue makes against the
     code, re-set its priority and class by *State* (never one the owner set or a ruling states), and find its root
     (below) before choosing a change. An owner ruling stays the item's spec: a ruling whose premise the triage
     contradicts pulls the item with that question. A re-set priority or class does not unapprove the item: it is
     built this round (an engine conclusion that does not reproduce aside, below), and its result row states the
     change. The plan states which claims held and which did not; a claim that did not hold is corrected on the issue
     under `## Evidence — triage`. A defect that does not reproduce is built as a verification item (below); an engine
     conclusion or recommendation that does not reproduce is re-set by *State*, stays open and moves to `pile:blocked`
     with `**Blocked on:** condition — an ## Evidence comment on this issue records a simulator run, benchmark run or
     replayed case at an origin/main commit after <the commit the triage ran on> that shows it` (owner rulings,
     2026-11-16); it is not built this round;
   - **the root,** with its code points. The root is where the defect starts, however deep. When investigating shows
     the cause sits in a deeper layer than the issue names, that deeper cause is this item's root and this PR fixes
     it. Never fix a symptom and file its root. A root that needs a ruling, or a budget past the bound below, pulls
     the item with that question, whose options include "mitigate the symptom now, with the root as its own P1".
     Only the owner may choose that option;
   - **the change,** and what is out of scope; **the lane:** branch `fix/<n>-<slug>` in directory `<n>`, both suffixed
     `-r<N>` (this round) after a pull or when either exists, based on `origin/main` unless a ruling names another;
   - **N,** for a duplicated rule, with the scan that counted it (run for the plan, not committed as a test);
   - **the consumers,** for a value whose meaning moves (the search that found them);
   - **the invariant:** one or two sentences that must hold after the merge;
   - **the tests:** a regression test that reproduces each defect and asserts the behaviour (for an engine conclusion
     reproduced only by live runs, the test pins the deterministic cause the plan finds, and the plan names the runs
     that showed it; with no such cause found, the item is pulled with that question, never landed without a test),
     and for each behaviour on `main` the change must not alter, the test that pins it (existing or new). For a change
     that must not alter behaviour, the oracle is captured by running `main`, at the commit the plan names, on the
     same inputs, through `main`'s entry points (its deciders) when the new units do not exist there; never typed by
     hand. No wall-clock or performance thresholds. A repo-scanning guard, census or lint only when you can name an
     incident where the same class came back after an earlier fix. Such a guard is exercised through the path that
     runs it, and reverting the fix makes it fail;
   - **the size budget:** estimated product and test lines. A product budget past twice the newest estimate (the
     proposal's, or a later one an owner ruling set) and 50 lines over it pulls the item before a lane, as 4.5 does.
     A stage over about 600 product lines is sub-staged here: the plan lists sub-stages that together deliver the
     ruled change and builds the first, its PR saying `Refs #<stage>`, and step 1 edits the stage down. No sub-stage
     leaves `main` with a known defect that a later sub-stage or stage must repair; where avoiding one needs a change
     to the ruled stage order, pull the item with that question, as the owner-reserved decisions below do;
   - **the pins,** for a stage: its ruling's, quoted;
   - **a probe,** when the plan chooses a mechanism (a classifier rule, a predicate, a library behaviour): the
     realistic inputs you ran it against before sending a lane, negatives first, and what each returned;
   - **the decisions.** Any choice about what a user sees, overriding a documented decision, deleting data,
     changing a contract's major version, or between options of very different size is not yours: pull the item
     with the question;
   - **a design critique,** for a plan that changes a contract, a schema or what a user sees, touches a security
     boundary or storage, makes a design choice a ruling left open, is estimated over 300 product lines, or changes
     this file (always). It reviews the plan, not the written change, which the review covers: one Fable critique,
     from an agent that did not write or plan the work, before a lane is sent: the Agent tool with `model: "fable"`,
     read-only, briefed to challenge the plan rather than approve it. Post it as `## Design critique` with what you
     declined and why. A declined point about a decision reserved for the owner pulls the item with that question.

   For a **verification** item, run the reproduction yourself. If the defect is dead, close the issue with a
   `## Closed` comment citing what fixed it and the evidence; an engine conclusion or recommendation is never closed
   for not reproducing, only re-set by *State* and blocked as the triage says. If it is alive, plan it as above.
2. **Lane.** Send a fresh agent on your model. Use `sonnet` only for a docs-only change outside `.claude/` and
   `CLAUDE.md`. Its prompt is literal text, with no shell expansion. The plan and rule files it names in the scratchpad
   are absolute paths; a repo path is relative to the lane's worktree, never the main checkout. It holds the issue, its
   rulings, your plan, the done-when, the branch, directory and base the plan names (new, or on an existing branch:
   rows 2, 6, 8, 10, 11, 12), and *Lane rules* below, pasted in verbatim.
   Run lanes in the background. Meanwhile, plan the next item; and once a round, check the 5 oldest ready `P3`s
   outside the round, other than engine conclusions or recommendations, with no `## Evidence — premise` in 30 days.
   One is dead only when a reproduction showing its defect at the commit it cites no longer shows it on `origin/main`
   (never a latent one, an engine conclusion or recommendation, or one without such a reproduction; an error or a
   moved code point is not death): close it under `## Closed` with both runs; on each other, post
   `## Evidence — premise` with what you ran.
3. **Verify.**
   - Bring the head up to `origin/main` first: merge it in, and send a conflict back to the lane. If `main` has
     moved since you planned, re-run the plan's consumer and N searches, and re-capture an oracle (4.1) whose
     behaviour the merged `main` changed.
   - Confirm the lane's head is the PR's head, and read the whole diff against the plan: a hunk the plan does not
     cover goes back to the lane once.
4. **Adversarial review.** The reviewer is independent: `/code-review`, running in its own context. Brief it to
   break the PR, not to approve it: the invariant, the pins (a stage's ruling's), the done-when, the defects the
   change could introduce, and what must not change. Your own diff read in *Verify* is quality control, not this
   review. Start the CI watch in the background at the same time.
   - **Every PR: `/code-review high <pr>`,** except a PR that touches a security boundary or storage (the items that
     take their own lane and PR, step 2): `/code-review xhigh <pr>`.
   - **A defeat pass** (a review briefed to get past the guard) only for a guard on a security or tenancy boundary
     that has live sites.

   Each finding is exactly one of:
   - **fixed:** it is part of this item. It breaks the invariant; or it is a defect in code this PR adds, other than
     one `origin/main` shows on the same inputs (the plan's oracle, 4.1, or a run on `origin/main`) that the PR makes
     reachable on no new input; or it is a crash, wrong result or regression the PR causes anywhere, on any seam, a
     root's or candidate's included; or it is a test or guard this PR ships that cannot fail; or it shares the item's
     root. A stage's PR is verified against its pins;
   - **evidence:** it questions the design itself, with no defect in this PR's code: an `## Evidence` comment on the
     root (*Filing what you find*), outside the cap. One that questions a stage's own design holds its PR at row 4
     until the owner rules;
   - **filed:** it is true, valid and not part of this item (*Filing what you find*, below); the verdict gives it one
     line: its root, and why that root is not this item's;
   - **declined:** one line in the PR body saying why. Either it is not true (not reproduced, not shown at `path:line`
     on `origin/main` or the PR head, and, for an engine conclusion, not shown by a recorded run), or it is not valid
     (as defined below), or an open issue already covers it (add the evidence there), or, on an exception delta (4.5),
     it is a mutation-survival or adversarial-edit finding against a test already shown to fail on `main`.
     - **declined, out of the stated domain:** the finding is a detector's reading of input that the component's
       design doc states is outside its domain, and a committed classifier puts the input there, both as they stand on
       `origin/main` and not as this PR changes them; and no stored text, corpus row or committed test shows it. It
       takes one line in the PR body under the class's name, with the classifier's proof, which is its record. Never
       for a crash, a hang, a cost bound, an authorization or tenancy finding, or a finding the component's acceptance
       bar blocks wherever it is shown. An input shown to come from a named source is not in the class: it joins the
       component's committed corpus. A differential reports the two populations apart.

   Post the verdict on the PR as `## Review — <head>`, with the fix list, the `evidence` findings and the issues
   filed. A review or delta is
   **clean** when no `fixed` landing is outstanding and unwaived.
5. **Fix and delta.** The fix list goes to the same lane (`SendMessage`) as one commit. It tells the lane to find, in
   the files the PR touches and in the PR body, the other statements of each fact a fix changes, fix them in the same
   commit, and the PR body's in the same step (a REST edit from a non-empty file, read back, its `Closes`/`Refs` lines
   unchanged), and list them in its return, the body's as old and new sentences. Each item states the property the fix
   must have; a list of cases is never the property. Where it names code to use (a predicate, reader or expression),
   it states that code's boundaries as read from the code before sending, and the property governs if the two
   disagree. If the fix redesigns a mechanism, probe the new design first, as in the plan.
   - **The delta.** An independent reviewer always runs it; the author of the commits never does. It reviews what
     changed since the reviewed head against the fix list and the invariant, and also checks those other statements.
     Brief it with that diff, the lane's list of them, and the PR body before and after when the fix edited it. The
     diff leaves out `main`'s commits; never brief the PR number, which would re-review the whole PR:

     ```bash
     git fetch -q origin main "pull/<n>/head"
     t=$(git merge-tree --write-tree <reviewed> "$(git merge-base <head> origin/main)" | head -1)
     git diff "$t" <head>
     ```

     Post its verdict on the PR as `## Delta — <head>`, with the reviewed head, the reviewer and each finding's
     landing.

   - **A fix delta with any `fixed` finding** gets one more fix and delta (a finding's fix's first one pulls it
     instead, *Filing what you find*). A second fix delta with any `fixed` finding pulls the item, unless each such
     finding is either a comment, docstring, document or missing test whose fix touches only comments, docstrings no
     code reads (not a model's or a route's), `docs/` or `tests/`, or local: its fix is in one file, at most 10 lines,
     with no new mechanism. That fix, if its commit keeps to those bounds, gets one exception commit and delta, once,
     outside the cap, where a `fixed` finding pulls the item, a statement finding aside, once per PR (below).
   - **A statement finding** is a `fixed` finding that one of the texts below, written or edited by this PR, misstates
     code that the delta's verdict shows right, quoting the run that shows it. The texts are a comment, a docstring no
     code reads (not a model's or a route's), a file under `docs/`, the PR body, or a test's name.
     - Code is right against the plan's invariant and against what the plan, its done-when or a ruling states for the
       case in question, whatever the text. For a design statement (*State*), a case that none of them states is never
       a statement finding.
     - A missing test of code so shown is a statement finding too, when the value it asserts is one the plan, its
       done-when, a ruling or the invariant states, not the code's current output.
     - Its fix changes only those texts and adds new tests. It changes no existing test's body, no pin, and no design
       statement that `origin/main` holds; a finding whose correction would change any of these lands as `fixed` on
       the code or as `evidence`.

     In the exception delta, a refresh's second delta (row 6) or a re-entry delta (row 12), a `fixed` finding does not
     pull the item, once per PR, when every such finding is a statement finding. Those findings get one statement fix
     and its delta, once per PR, outside the cap. The fix is a commit, a PR-body edit, or both. Any `fixed` finding in
     that delta pulls the item, and a finding's fix (*Filing what you find*) gets no statement fix.

     The statement delta is briefed the diff and the PR body before and after the fix. It checks that:
     - every file outside `docs/` and `tests/` is unchanged once comments and those docstrings are removed;
     - only the texts the findings named, and new tests, changed;
     - no existing test's body, no pin and no design statement `origin/main` holds changed;
     - each corrected statement matches the code;
     - each added test asserts the stated value and fails under a mutation at the boundary it pins.
   - **Size.** Passing twice the plan's product budget (or the newest budget an owner ruling set after it; never one
     you restated) and 50 lines over it pulls the item, as does growth carrying an owner-reserved decision, and a
     finding's fix past its bounds, or a `fixed` finding that would take it past them (*Filing what you find*). Test
     lines never count against it (#2198). Any smaller overrun, and any test overrun, is stated, with the new
     estimate, in the delta and the merge-ready.
   - **Never review the same code twice.** Each plan gets at most one design critique, and each PR one adversarial
     review and two fix deltas, plus the exception and statement ones above; more fix rounds pull the item to the
     owner (a rebuild, row 13, is a new plan and PR). A re-entry, a refresh, a conflict resolution or a change the
     owner asks for is a delta of only what is new, outside that cap. A whole-PR review is never repeated, nor run
     as a delta.
   - **No cap narrows a design change.** A stage's budget is the one its ruling sets, split by sub-staging (4.1)
     when it is over about 600 product lines; the sub-stages together still deliver the ruled change. Reaching the
     size bound or the fix-round cap pulls it to the owner with the question, and never narrows the change.
6. **Merge-ready.** Every required context must be `SUCCESS` or `SKIPPED` on the head:

   ```bash
   req=$(gh api repos/FaultMaven/faultmaven/rules/branches/main --jq \
     '[.[] | select(.type=="required_status_checks") | .parameters.required_status_checks[].context] | unique')
   gh pr view <n> --json statusCheckRollup | jq -r --argjson req "$req" '
     [.statusCheckRollup[] | {n: (.name // .context), t: (.startedAt // ""),
       c: (if (.status // "COMPLETED") != "COMPLETED" then "PENDING" else (.conclusion // .state) end)}] as $all
     | $req | map(. as $r | ([$all[] | select(.n == $r)] | sort_by(.t) | last) as $hit
                  | "\($r)=\($hit.c // "MISSING")") | join("  ")'
   ```

   - **A flake:** re-run it once, and add the run to its issue under `## Evidence`, filed if none is open (search
     first): the issue records the flake, and its root fix still follows. A running check reads `PENDING` (its
     `completedAt` is `0001-01-01T00:00:00Z`). Having re-run past it, its root fix is this round's work: in the item's
     PR when the flake's code is on the item's seam, else in its own small PR, under step 4 in full, as approved work,
     like a `main red` repair asked for in session. That PR takes the next free lane ahead of any **Next** item,
     counts toward the round's lanes but not its items, is not held back by the `in flight` limit, and is
     reported in the result. A re-run plus an issue is never the fix (4.1, *Filing what you find*).
   - **An outside-service outage:** wait it out; if it outlasts the round, report the PR as `waiting on <service>`.
   - **A failure the merge base also has:** it is `main`'s. File it as a ready `P1` issue,
     `main red: <check> at <sha>` (search first), and post a `## Note — main red` on the Queue. The PRs it blocks are
     reported as `waiting on main`. The repair is proposed and approved like any item, unless the owner asks for it in
     session, which approves it as an item of its own: it is built at once, under step 4 in full, in the next free
     lane.

   **The vouched-head check.** The head you vouch for must be the last reviewed head (the head in the heading of the
   last `## Review` or `## Delta`), plus only clean merges of `main` and commits that change no file. Only the word
   `clean` passes; anything else is a code change, and gets a delta first:

   ```bash
   git fetch -q origin main "pull/<n>/head"
   git merge-base --is-ancestor <reviewed> <head> || { echo "code: <reviewed> is not an ancestor of <head>"; exit 1; }
   for c in $(git rev-list --first-parent <reviewed>..<head>); do
     read -r _ p q extra <<<"$(git rev-list --parents -n1 "$c")"
     if [ -z "$q" ]; then [ "$(git rev-parse "$c^{tree}")" = "$(git rev-parse "$p^{tree}")" ] || { echo "code: $c"; exit 1; }; continue; fi
     [ -z "$extra" ] && git merge-base --is-ancestor "$q" origin/main \
       && t=$(git merge-tree --write-tree "$p" "$q") && [ "$(printf '%s\n' "$t" | head -1)" = "$(git rev-parse "$c^{tree}")" ] \
       || { echo "code: $c"; exit 1; }
   done
   echo clean
   ```

   A PR is merge-ready only when, on its final head: every lane on it has ended, so nothing pushes after you vouch; no
   item it closes is in `pile:blocked` (row 7's exception aside); it is not waiting on a ruling on its design (row 4);
   the review and every delta are clean, with every finding landed or waived by a live ruling; the vouched-head check
   prints `clean`; every required check is green; it is not a draft; and on it you re-ran each lane's test command for
   any of its tests CI did not run there (a `skipif` the CI jobs meet, a suite the `changes` job skipped; `real_llm`
   only on the owner's approval). Then comment `## Merge-ready — <head>` with the base, the plan link, the design
   critique and its declined points, the review level, each delta's range and reviewer, the findings fixed, evidence,
   filed, declined and waived, the size against the budget, any command you re-ran with its tail output, and the
   checks.

To **pull** an item:
1. stop its lane;
2. move it to `pile:blocked` with `**Blocked on:** an owner ruling on …`, stating what stopped it and the options,
   then post `## Pulled` on it, saying why, the narrowest option that closes the item first (the exception or
   statement fix, 4.5, where it applies). For size or a deep root: build at the new estimate, mitigate now with the
   root as its own P1, or drop. For the fix cap: one more fix and delta of the named fix first, then merge as is,
   re-plan, or drop;
3. close its PR with a `## Pulled` comment saying why. On a PR shared with other items, have the lane take the
   item's part out instead, and remove its `Closes`/`Refs` line from the PR body (`gh api -X PATCH`, read back).
   Then check that nothing will close it and its body no longer names it: it must print `none` (`error`: unread):

   ```bash
   p=<pulled>; k='\b(close[sd]?|fix(e[sd])?|resolve[sd]?'
   s="):?[[:blank:]]+((FaultMaven/faultmaven)?#|https://github\.com/FaultMaven/faultmaven/issues/)$p\b"
   grep -iqE "$k$s" <<<"Closes FaultMaven/faultmaven#$p" || { echo error; exit 1; }
   c=$(git log --format=%B origin/main..<head>) && b=$(gh pr view <n> --json title,body --jq '.title, .body') || { echo error; exit 1; }
   l=$(gh api graphql -f query='{repository(owner:"FaultMaven",name:"faultmaven"){pullRequest(number:<n>){closingIssuesReferences(first:50){nodes{number}}}}}' \
     --jq '.data.repository.pullRequest.closingIssuesReferences.nodes[].number') || { echo error; exit 1; }
   { grep -iqE "$k$s" <<<"$c" || grep -iqE "$k|refs$s" <<<"$b" || grep -qx "$p" <<<"$l"; } && echo named || echo none
   ```

   A commit message that names it pulls the whole PR;
4. carry on with the others.

**Filing what you find.** Whether a finding turns up while you investigate, plan, build or review:
- **File it** when it is **true** (reproduced, or shown at `path:line` on `origin/main`), **valid** (a real defect or
  gap, reachable today or latent; a style preference, a simplification that changes no outcome, or a finding 4.4
  declines as out of the stated domain, is not) and **not
  part of the item** (a different root). Its body carries `**Reach:**`: who hits it today and how, or, for a latent
  one, what would make it reachable, if known; for an engine conclusion or recommendation (never a deterministic
  defect), it adds the reproduction (the simulator scenario, benchmark problem or replayed case, the runs that showed it
  out of those made, and the commit), or `not reproduced on origin/main`, naming nothing else from a private repo, and one not
  reproduced on `origin/main` is filed only when a recorded run at any commit or on a branch showed it, naming that
  run (for an engine conclusion, that run is what makes it true under this rule and under *Rules*); its priority
  follows from that line by *State* (a latent one is a ready `P3`, or `P1` if *State* makes it one). File it as you
  find it (a batched one in its item's batch issue, below), with `Found while working on #<n>`, the evidence, a pile,
  a priority, a class and an area. A true, valid finding is never left unrecorded: it is filed, a line in a batch
  issue, or an `## Evidence` comment, as these rules place it. These rules govern how a finding is recorded and found
  again, never whether it is.
- **Search open and closed issues first,** by words and by the root's code point (its file and function or symbol),
  and record the search: the new issue or batch line carries `**Searched:**` with each query and the issues it
  found, or `none`. A finding with the same root as an open issue is evidence there (`## Evidence`), whatever its
  symptom or reproduction; when its priority is higher, that issue takes it (a re-set, *State*), unless the owner
  set that issue's priority, which goes to *Needs your call*. If a closed issue matches, cite it in the new issue.
  Findings that share one root go in one issue.
- **Classify it first** (*State*). A finding that shares a `root-issue`'s root is an `## Evidence` comment on it, not
  a new issue. Only one a stage must deliver is also filed, in `pile:blocked` with `**Blocked on:** an owner ruling
  on its place in #<root>`, and appended to the root issue's `**Blocks:**` line (a body edit); the next ruling on the
  root places it. One on a `root-candidate`'s seam is evidence there, and is also filed as ordinary work, keeping its
  place, when it is reachable or `P1`/`P2` (the evidence says `filed as #<f>`). A design flaw on a seam with no open
  root is a design check (*Pick*). Any other finding made while working on a root's issue is named in an
  `## Evidence` comment there: `different root, filed as #<f>`.
- **An item's out-of-scope `P3` chore and latent `P3` defect findings are batched:** its chore findings go into one
  `class:chore` issue for the item, and its latent defect findings into one `class:defect` issue for the item, each a
  checklist with `Found while working on #<n>`, opened by its first finding (before the PR, if found while planning),
  closed when its list is done, and planned one item per seam, in the P3 batch (*Pick*).
  A reachable defect finding, and a `P1`/`P2` finding of either class (a `main red`, a flake), is filed one each.
- **Fix the item's own root, a symptom of it, or a part of it in its PR;** file it only when a ruling waived it. A
  finding that belongs to none of this PR's items (4.4's `fixed` says which do), however found, is never fixed in this
  PR, even in code the PR edits, unless the owner orders it (a live ruling on one of its items, or a change the owner
  asks for, 4.5) or 4.6 places a flake's fix here (owner ruling, 2026-11-29). These rules place its fix: an open
  issue's PR, its own PR, the P3 batch, a stage, its own PR this round when it qualifies (next bullet), else the lane
  of the seam it is on once this PR merges (*Pick*), or, for a flake on the item's seam, this PR (4.6).
- **A finding's fix is built in the same round** (owner rulings, 2026-11-30). A finding qualifies when it is filed
  between this round's approval (step 3) and its result, from a plan, review, delta or lane's return, and, after its
  plan's triage (4.1), is a `class:defect` `P1` or `P2` issue in this repo's `pile:ready`, reachable today by its
  `**Reach:**` line; is not a `main red` or a flake (4.6); is not on an open root's or `root-candidate`'s seam;
  touches no security boundary or storage (*Pick*); and its plan needs no owner-reserved decision and no design
  critique, and states a fix of at most one file outside `tests/` and `docs/` and 30 added product lines. A triage
  re-set below `P2` or out of `class:defect` disqualifies it (4.1's "does not unapprove" does not apply here); a
  finding filed earlier goes to the proposal. Qualifying findings on one seam share one PR and count as one; the
  bounds hold for the whole PR, and one that qualifies after that PR's review waits for the next proposal. Its fix is
  approved work, at most two dispatched a round (at each dispatch, of those the agent count admits, the
  highest-priority one waiting, then the earliest filed), each counted as three agents (lane, review, one delta), plus
  one when it shares a seam with an open PR (row 6's refresh), and dispatched only while the proposal's stated agent
  count plus every finding's fix dispatched this round, this one included, stays at most 16. It is based on
  `origin/main`: the open-PR seam skip (*Pick*) does not hold it, and whichever of it and the PR on that seam merges
  second takes row 6's refresh. Its review is briefed on these bounds. A head past either bound at Verify (4.3), a
  `fixed` finding whose fix would pass one, or any `fixed` finding in its first fix delta (4.5; a refresh's delta
  follows row 6) pulls it: its PR is closed under `## Pulled` and it returns to `pile:ready` for the next proposal as
  an ordinary item, awaiting no ruling (in place of *To pull an item*'s step 2), and it still counts toward the cap.
  Its own findings are placed by these rules, never built that round. One that the cap, the agent count or the `in
  flight` limit leaves unbuilt waits in `pile:ready` for the next proposal.

## 5. Report on the Queue

```
## Round <N> — result
| # | outcome (merged · merge-ready · carried · closed by verification or sweep · pulled · blocked on a condition (4.1) · waiting on main or <service>) | PR | product +/− | tests +/− |
Closed <x> · Filed <y> · Net lines: product <p>, tests <t> · Open <before> → <after>
Data: 14-day ratio <r> · open at the last four proposals <a> → <b> → <c> → <d>
Filed: #<n> (P<k>) — <what, found while working on #<m>> — one line each, and each line added to an earlier round's batch issue
Waiting: #<n> — a qualifying finding not built (*Filing what you find*): cap · agent count · in flight · after the review of the finding's fix on its seam — one line each
Waiting on you: queue each PR at its vouched head: gh pr merge <n> -R FaultMaven/<repo> --match-head-commit <sha> (plus --squash outside core)
```

Post it when every dispatched item, flake's fix and finding's fix is merged, merge-ready, closed, pulled, blocked on a
condition or waiting, with a row per item and its PR (none for one blocked on a condition), and one per flake's fix
(4.6) and finding's fix; the PR column reads `private` for a private repo's PR (*Rules*). Every report states those
four numbers, lists every issue filed and every line added to an earlier batch issue. It carries forward a row for
every PR still open from an earlier round, until that PR merges or closes; a carried row adds nothing to the four
numbers, which count each PR in the round that first reports it. Then stop.

## Lane rules (sent verbatim)

- **Implement the plan; do not re-plan.** Where the code disagrees with the plan, stop and report what you found.
- **Worktree:** the branch, directory and base your brief names. A new lane runs, as one command,
  `git fetch origin main && git worktree add -b <branch> /home/swhouse/product/faultmaven/.claude/worktrees/<dir> <base>`,
  and stops and reports if the branch or the directory exists. A lane on an existing branch works in that directory,
  adding it with `git worktree add /home/swhouse/product/faultmaven/.claude/worktrees/<dir> <branch>` if only the
  branch exists, or as a new lane if neither does. Never work in the main checkout, and never delete its `./data`.
- **Before pushing,** run `black --check faultmaven/ tests/`, `ruff check faultmaven/ tests/`, `lint-imports`, the
  tests that cover the change or pin text it edits, and the repo-wide guard suites (`tests/unit/ci`,
  `tests/unit/architecture`) in CI's environment, at most four workers, plus
  `python scripts/check_contract_version.py` if `docs/reference/api/` moved. A push whose whole PR diff CI's
  classifier calls docs-only skips only black, ruff and `lint-imports`: from the worktree root,
  `git diff --name-only --no-renames $(git merge-base origin/main HEAD) HEAD > changed.txt`, then
  `RESOLVED=true GITHUB_OUTPUT=/dev/stdout python3 .github/scripts/classify_docs_only.py; rm changed.txt`, which must
  print `docs_only=true`. Not the rest of the suite: CI runs it.
- **Tests** reproduce the defect and assert behaviour; for an engine conclusion, they pin the deterministic cause the
  plan names. No wall-clock thresholds, and no repo-scanning guard unless the plan names one. Keep within the plan's
  size budget, and say so if you cannot.
- **Closing keywords go in the PR body only**, never in the title or a commit message, one issue per line. The body
  says `Closes #<n>` only when the issue as written is delivered. Otherwise it says `Refs #<n>`, and you comment on
  the issue, under `## Delivered`, naming what was delivered.
- **Return:** the PR URL, each command with its tail output, `git status --short`, every departure from the plan, and
  anything outside the plan you found, with its evidence. You do not file it; the owning agent does. For a fix commit,
  also each other statement of a changed fact you fixed (line, old, new; for the PR body, old and new sentences).

## Rules

- **Never merge.** Adding a PR to the merge queue is merging. The owner may authorize merging for the current
  session only, in as many words, and the authorization never carries over.
- **Write to issues and PRs only what these steps call for.** Every comment carries its heading (*State*). Close an
  issue only for a reason *State* allows.
- **Nothing written to the Queue names a private repo's PR or its merge command;** the owner gets them in session.
- **Never ask mid-build:** pull the item instead. Never build an item with an open question.
- **Never stack PRs.** Never hand over a PR that is not merge-ready.
- **Never quote a closing keyword followed by an issue number** in a PR body or comment, not even in a code span:
  the queries here read code spans.
- **Never file or relay a finding you have not verified:** reproduced, or shown at `path:line` on `origin/main`; for
  an engine conclusion, a recorded run that showed it (*Filing what you find*).
- **Never poll CI in the foreground,** and never from a lane or a review.
