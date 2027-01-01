# Verifying a shipped runbook

What `status: verified` means on a runbook under `resources/knowledge/runbooks/`, and how one gets it. Only a verified runbook
ships: the pack build leaves every other status out, and CI refuses a pack that holds one. The runbook format is
in [runbook-content-architecture.md](../architecture/knowledge-and-ai/runbook-content-architecture.md); the pack build is in
[kb-pack-architecture.md](../architecture/knowledge-and-ai/kb-pack-architecture.md).

## What it claims

On the day in `verified_on`, the checked claims agreed with the vendor's own documentation or source. Where
`verification_method` is `documentation-review`, **no command was run**, no system was observed, and no human expert has
read the runbook unless `verified_by` says so.

```yaml
status: verified
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
```

`verified_by` names who checked and how, never a bare name or a team. An edit to the body voids the sign-off until the change
has been reviewed.

## What it requires

1. **Commands.** Every command, flag, query, API call and configuration key exists with that spelling and meaning in the
   vendor's documentation, for a version the runbook's Applicability names.
2. **Risk.** Every step that changes something says what it can destroy or interrupt and whether it can be undone. A
   destructive step carries its precondition, and the check for it, in the same section as the command, because the copilot
   quotes one section at a time. A step that deletes something first shows, with a command that only reads, exactly what
   will go, and can reach nothing else; it says what is lost for good. Where that is data someone keeps (keys, rows,
   volumes, files, a node's disks), it says that the owner decides and that it is not run without their agreement.
3. **Indicators.** An indicator that separates one cause from another does not also fit the other.
4. **Facts.** Defaults, limits, versions, error strings and column names match the vendor's page or source.
5. **Sources.** Each claim is tied to a primary page read during the review. Blogs and Q&A sites support nothing.
6. **Coverage.** Every command in an Intervention, every step that changes something and every separating indicator is checked,
   and at least 80% of the rest. The author's own thresholds are worded as rules of thumb.
7. **Gates.** `runbook_validator.py` passes, and no cause exceeds 3,000 characters.

The reviewer does not apply its own fixes, and every change made after the review is read again before the status is set.

## Steps an AI review does not sign

A person who has done the step, and who owns what it touches, must approve:

- a step that can lose data or availability by an amount no page bounds even when done as documented (a forced volume detach,
  a forced quorum or election, a hand edit of Terraform state), or whose precondition cannot be checked in the runbook;
- any change to who may do what: RBAC and IAM grants, SELinux policy, turning TLS verification off, opening a firewall.

Without that approval the step is not in the runbook: it says to collect the evidence and take it to the owner. The rest of the
runbook can still be verified.

`terraform force-unlock` is not such a step: it removes only the lock, the vendor states its precondition, and the runbook
carries the check beside the command and says not to run it when the check cannot be made.
