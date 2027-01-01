---
id: "terraform-state-lock"
title: "Terraform State Lock Stuck or Orphaned"
domain: application
service: terraform
symptom_class: [timeout]
severity: high
scope: global
version: "2.0.2"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [terraform, state, lock, iac, infrastructure-as-code, dynamodb, s3-backend, terraform-cloud]
difficulty: intermediate
---

## Symptom Recognition

- `Error acquiring the state lock` with a `Lock Info` block containing `ID`, `Who`, `Operation`, `Created` fields
- `ConditionalCheckFailedException: The conditional request failed` during S3+DynamoDB backend lock acquisition
- Terraform commands fail at once with the lock error when `-lock-timeout` is not set (the default is `0s`); with `-lock-timeout` set they retry for that long and then fail
- CI/CD pipelines time out because a prior run was killed before releasing the lock
- `Error: Error releasing the state lock` after a completed operation, leaving an orphaned entry for the next run
- `ResourceNotFoundException` when the DynamoDB lock table does not exist

## Applicability

- Terraform v1.0 through v1.11+ and OpenTofu v1.6+
- Any backend that supports locking: S3 (DynamoDB table or S3 lock file), Azure Blob Storage, GCS, Consul, Terraform Cloud/Enterprise, or local filesystem. With local state, `terraform force-unlock` cannot release a lock held by another process: ending that process is what releases it.
- The DynamoDB commands (Step 4's `get-item`, Step 6, Cause C) apply only when the S3 backend sets `dynamodb_table`, which current Terraform documents as deprecated. With `use_lockfile = true` (Terraform 1.10 and later; experimental in 1.10) the lock is the S3 object `<key>.tflock` beside the state, and an empty DynamoDB lookup says nothing about it.
- Requires shell access to the Terraform working directory, credentials for the state backend, and (for force-unlock) write access to the lock storage

## Diagnostic Steps

### Step 1: Capture the Lock Info block

Record the full lock metadata from the error output. All downstream steps depend on these values.

```bash
terraform plan 2>&1 | grep -A 10 "Lock Info:"
```

Expected output: a block with `ID`, `Path`, `Operation`, `Who`, `Version`, `Created` fields. Note the `ID` value (needed for force-unlock), the `Path` value (with S3+DynamoDB, the lock item's exact `LockID`) and the `Who` field (`user@hostname` of the lock holder).

### Step 2: Check whether the locking process is still alive

Verify that the process identified in `Who` is actively running a Terraform operation before considering force-unlock.

```bash
# Remote machine (SSH to hostname from Who field)
ssh <hostname-from-who> "ps aux | grep '[t]erraform'"

# GitHub Actions — check in_progress runs
gh run list --workflow=terraform.yml --status=in_progress

# Local machine fallback
ps aux | grep '[t]erraform'
```

Expected output: if any Terraform process is listed or a CI job shows `in_progress`, the lock is legitimate — do not force-unlock. An empty result counts only if you looked where the holder runs: the host (or container) named in `Who`, every CI system that runs this state, and the person named in `Who`. If the holder cannot be checked, treat the lock as live.

### Step 3: Calculate lock age

Compare the `Created` timestamp (UTC) from Step 1 to now. Age is a rule of thumb, not proof: a long apply can hold its lock for more than an hour.

```bash
lock_created=$(date -d "2026-05-12 10:30:00 UTC" +%s)
now=$(date +%s)
age_minutes=$(( (now - lock_created) / 60 ))
echo "Lock age: ${age_minutes} minutes"
```

Expected output: `Lock age: N minutes`. A value far above the usual run time supports an orphaned lock only together with Step 2 showing that the holder is gone; age alone never justifies a force-unlock.

### Step 4: Inspect the backend lock entry directly

Query the lock storage to confirm the entry exists and retrieve its raw content. Useful when the Terraform error is incomplete or `force-unlock` itself fails to initialize.

```bash
# S3+DynamoDB
aws dynamodb get-item \
  --table-name terraform-locks \
  --key '{"LockID": {"S": "<bucket>/<key>"}}' \
  --consistent-read \
  --region <region>

# Azure Blob
az storage blob show \
  --container-name tfstate \
  --name <state-blob-name> \
  --account-name <storage-account> \
  --query "properties.lease"

# GCS: the lock is its own object beside the state, <prefix>/<workspace>.tflock
# (default.tflock for the default workspace)
gsutil stat gs://<bucket>/<prefix>/<workspace>.tflock
```

The DynamoDB `LockID` is the S3 bucket name, a slash, then the state's key (for example `my-terraform-state/production/terraform.tfstate`); it is the `Path` value from Step 1. A key without the bucket name matches nothing and reads as "no lock".

Expected output: for DynamoDB, an `Item` whose `Info` attribute holds the lock metadata if the lock is held; no `Item` if already released. For Azure, a lease state of `leased` if held. For GCS, the `.tflock` object exists while the lock is held and is absent once it is released. An empty/missing result for the right key means the lock is already gone and the error may be transient.

### Step 5: Check for zombie Terraform processes on the local machine

If `Who` in Step 1 points to the current machine, look for Terraform processes that are still alive (suspended, backgrounded, or in a frozen shell).

```bash
ps aux | grep '[t]erraform'
lsof 2>/dev/null | grep terraform.tfstate   # local state only
```

Expected output: a listed Terraform process (a `T` in the `STAT` column means it is suspended). With local state, `lsof` shows its open handle on the state file; with a remote backend there is no local state file to hold, so an empty `lsof` rules nothing out. Note the PID for resolution.

### Step 6: Check whether the DynamoDB lock table exists

Run this step only when the error message contains `ResourceNotFoundException`.

```bash
aws dynamodb describe-table \
  --table-name terraform-locks \
  --region <region> \
  --query "Table.TableStatus"
```

Expected output: `"ACTIVE"` if the table exists and is ready. A `ResourceNotFoundException` error means the table is absent.

## Causes

### Cause A: Orphaned lock from a killed CI/CD pipeline run

**Statement:** A prior CI/CD pipeline run was terminated (runner timeout, spot instance preemption, manual cancellation) before Terraform could release the state lock, leaving an abandoned lock entry in the backend.

**Chain:**
- root: a CI/CD pipeline run holding the exclusive state lock is killed abruptly (SIGKILL or runner teardown)
- s1: the lock-release call never executes, so the lock record persists in the backend indefinitely
- D: subsequent runs hit `Error acquiring the state lock` until the orphaned entry is removed (points at Symptom Recognition)

**Indicators:**
- root: [Symptom] `Who` field identifies a CI runner hostname, not a developer workstation
- s1: [Step 2] no active Terraform process found on the lock owner host and no CI job is `in_progress`
- s1: [Step 3] lock age is well beyond the pipeline's usual run time (over 60 minutes as a rule of thumb)

**Interventions:**
- **remediation** (root): stop runs from being killed while they hold the lock: set the CI job timeout well above the longest apply, run applies on non-preemptible runners, and do not cancel a job during `apply`. Clear the existing lock with the mitigation below. **Verification:** the next long apply finishes inside the job timeout and the following `terraform plan` reports no lock error.
- **mitigation** (s1): force-unlock the orphaned lock record. **Precondition:** it is your own pipeline's lock, and Step 2 shows the run that took it has ended and nothing else is running on this state. If that cannot be shown, do not run it.

  ```bash
  # Save the current state first
  # The file holds any secrets in the state in plain text: keep it out of shared storage, delete it afterwards
  terraform state pull > state-backup-$(date +%Y%m%d%H%M%S).json
  # Only after Step 2 shows the lock holder is gone. Asks for confirmation;
  # in a non-interactive shell add -force
  terraform force-unlock <lock-id-from-step-1>
  ```

  **Risk:** the command removes only the lock and does not modify infrastructure, but it cannot be undone. If the holder was in fact still writing, two writers can corrupt the state. Restoring a backup with `terraform state push <backup.json>` is refused when the backup's lineage differs or the remote serial is higher; `-force` disables those checks, overwrites the remote state and is not recommended. The killed run may have applied only part of its changes: read the next plan before applying. **Duration:** the lock is released at once. **Verification:** `terraform plan` completes without a lock error. On S3+DynamoDB, `aws dynamodb get-item --table-name terraform-locks --key '{"LockID": {"S": "<bucket>/<key>"}}' --consistent-read --region <region>` returns no `Item`. Do not expect an empty table: Terraform keeps a `<bucket>/<key>-md5` digest item for each state, and other states' locks share the table.

---

### Cause B: Concurrent parallel Terraform runs against the same workspace

**Statement:** Multiple CI/CD jobs or developers triggered Terraform operations against the same state simultaneously, causing live lock contention rather than an orphaned lock.

**Chain:**
- root: two or more Terraform operations are triggered against the same state at once (parallel pipeline triggers, matrix builds, manual re-runs)
- s1: the backend grants the lock exclusively, so the second operation blocks until `-lock-timeout` expires or fails immediately
- D: the second run reports `Error acquiring the state lock` while the first run still holds it (points at Symptom Recognition)

**Indicators:**
- root: [Symptom] error appears during a period of high commit/deployment activity
- s1: [Step 2] an active Terraform process or an `in_progress` CI job is found for the lock owner
- s1: [Step 3] lock age is within the usual run time (under 30 minutes as a rule of thumb)

**Interventions:**
- **remediation** (root): add concurrency controls to the CI/CD pipeline to serialize Terraform operations so parallel triggers can never collide. Roll back by removing the `concurrency` / `resource_group` key.

  ```yaml
  # GitHub Actions: one group per state, not per branch
  concurrency:
    group: terraform-production
    cancel-in-progress: false
  ```

  ```yaml
  # GitLab CI
  resource_group: terraform-production
  ```

  With GitHub Actions only one run waits per group by default: a newer run cancels the one already pending. **Verification:** trigger two pipeline runs simultaneously and confirm the second queues behind the first rather than failing with a lock error.
- **mitigation** (s1): wait out the active operation by extending the lock timeout instead of force-unlocking.

  ```bash
  terraform plan -lock-timeout=10m
  ```

  **Risk:** none — wait for the active operation to finish; do not force-unlock. **Duration:** up to the specified timeout plus plan/apply execution time; typically 1–30 minutes. **Verification:** confirm the command acquires the lock and completes once the first operation releases it.

---

### Cause C: Missing or misconfigured DynamoDB lock table

**Statement:** The DynamoDB table configured as the Terraform state lock backend does not exist or has an incorrect key schema, causing every Terraform operation to fail before acquiring a lock.

**Chain:**
- root: the S3 backend's DynamoDB lock table is absent, was deleted, or was created with a key other than a `LockID` String hash key
- s1: Terraform cannot read or write lock entries; an absent table raises `ResourceNotFoundException`
- D: every Terraform operation against the workspace fails before acquiring a lock (points at Symptom Recognition)

**Indicators:**
- root: [Step 6] `ResourceNotFoundException` returned by `aws dynamodb describe-table`
- s1: [Symptom] error message contains `ResourceNotFoundException` (not `ConditionalCheckFailedException`, which means the table works and the lock is held)

**Interventions:**
- **remediation** (root): confirm the backend block's `dynamodb_table` and `region` name the table every other user of this state locks in, correct the block if they do not, then re-initialize. If the table never existed or was deleted, create it with the mitigation below.

  ```hcl
  terraform {
    backend "s3" {
      bucket         = "my-terraform-state"
      key            = "production/terraform.tfstate"
      region         = "us-east-1"
      dynamodb_table = "terraform-locks"
      encrypt        = true
    }
  }
  ```

  Run `terraform init -reconfigure` after fixing the backend block. **Precondition:** `bucket` and `key` are unchanged: `-reconfigure` ignores the earlier backend configuration and migrates no state. If they changed, use `terraform init -migrate-state`. `dynamodb_table` is deprecated in current Terraform; `use_lockfile = true` is the S3-native replacement.

  **Verification:** run `aws dynamodb describe-table --table-name terraform-locks --region <region> --query "Table.TableStatus"` and confirm `"ACTIVE"`, then run `terraform plan` and confirm it completes without a lock or initialization error.
- **mitigation** (root): create the missing table. **Precondition:** Step 6 was run against the account and region in the backend block and the table is absent there.

  ```bash
  aws dynamodb create-table \
    --table-name terraform-locks \
    --attribute-definitions AttributeName=LockID,AttributeType=S \
    --key-schema AttributeName=LockID,KeyType=HASH \
    --billing-mode PAY_PER_REQUEST \
    --region <region>
  ```

  **Risk:** does not modify state files and can be undone by deleting the table. If colleagues lock in another table, two tables mean runs no longer see each other's locks. **Duration:** usable once the table is `ACTIVE`. **Verification:** `aws dynamodb describe-table --table-name terraform-locks --region <region> --query "Table.TableStatus"` returns `"ACTIVE"`.

---

### Cause D: Zombie Terraform process on local machine holding the lock

**Statement:** A Terraform process on the local machine was suspended, backgrounded or left in a frozen shell and is still alive, so it still holds the state lock even though the terminal session appears idle.

**Chain:**
- root: a Terraform process is suspended (Ctrl-Z), backgrounded, or left in a frozen shell, retaining the state lock without making progress
- s1: the process keeps its lock (the backend lock record, or with local state a lock on the open state file) while appearing detached from any active terminal
- D: new operations fail with `Error acquiring the state lock` despite an apparently idle session (points at Symptom Recognition)

**Indicators:**
- root: [Step 1] `Who` field contains the local machine hostname
- s1: [Step 5] `ps aux` finds a Terraform process on the local machine that is suspended or that nobody is watching
- s1: [Step 5] with local state only, `lsof` shows its open handle on `terraform.tfstate`

**Interventions:**
- **remediation** (root): end the process gracefully so that it releases its own lock. If its terminal is still reachable, bring it back (`fg`) and let it finish, or press Ctrl-C once. **Precondition:** the PID is a Terraform process of the user in `Who` from Step 1, running in this working directory, not another Terraform run.

  ```bash
  # The file holds any secrets in the state in plain text: keep it out of shared storage, delete it afterwards
  terraform state pull > state-backup-$(date +%Y%m%d%H%M%S).json
  kill -TERM <pid-from-step-5>   # once: asks Terraform to shut down
  kill -CONT <pid-from-step-5>   # a suspended process acts on it only when resumed
  ps -p <pid-from-step-5>        # repeat until it is gone
  ```

  **Risk:** interrupting an apply cannot be undone and can leave its changes partly made. Wait for the exit: a second signal or `kill -9` ends Terraform at once and can lose state data. **Verification:** the process is gone, `terraform plan` reports no lock error and its changes are understood before the next apply.
- **mitigation** (s1): remove a lock record the process left behind in a remote backend. **Precondition:** the process has exited (`ps -p` shows nothing) and the lock error remains.

  ```bash
  terraform force-unlock <lock-id-from-step-1>
  ```

  **Risk:** cannot be undone; if the process is still alive it can write without the lock and corrupt the state. With local state the command does not work for another process's lock: that lock goes when the process ends. **Duration:** the lock is released at once. **Verification:** `terraform plan` reports no lock error.

---

### Cause E: Backend lock release failed after a successful apply

**Statement:** The Terraform apply completed successfully but a transient backend error prevented the state lock from being released, leaving an orphaned lock entry despite the infrastructure changes being applied.

**Chain:**
- root: after writing the new state, Terraform's call to delete the lock record fails (network blip, rate limit, or backend timeout)
- s1: the lock record persists even though the apply is fully recorded and the state is intact and consistent
- D: the next `terraform plan` or `apply` hits `Error acquiring the state lock` (points at Symptom Recognition)

**Indicators:**
- root: [Symptom] `Error: Error releasing the state lock` appears in the prior run's output immediately after `Apply complete!`
- s1: [Step 4] lock entry still exists in the backend although the prior run printed `Apply complete!`
- s1: [Step 3] the lock's `Created` time matches the start of that run

**Interventions:**
- **remediation** (root): force-unlock the stale record, then confirm state integrity. **Precondition:** the prior run printed `Apply complete!`, its process has exited (Step 2), and the lock `ID` is the one that run failed to release.

  ```bash
  # Only after the run that took the lock has exited; asks for confirmation
  terraform force-unlock <lock-id-from-step-1>
  ```

  **Risk:** removes only the lock, cannot be undone; if another run holds this lock, two writers can corrupt the state.

  ```bash
  terraform state list
  terraform show -json | jq '.terraform_version, .format_version'
  ```

  **Verification:** run `terraform plan` and confirm it reports no changes (since the apply already completed) and no lock error. On S3+DynamoDB (`dynamodb_table` set), also confirm `aws dynamodb get-item --table-name terraform-locks --key '{"LockID": {"S": "<bucket>/<key>"}}' --consistent-read --region <region>` returns no `Item`; with `use_lockfile` the lock is the `<key>.tflock` object instead. The table is not empty after a release: the `<bucket>/<key>-md5` digest item stays.
- **mitigation** (s1): while the precondition above is being checked, let the next run wait in case the lock clears.

  ```bash
  terraform plan -lock-timeout=5m
  ```

  **Risk:** none to the state; the run fails after the timeout if the lock is still there. **Duration:** up to the timeout. **Verification:** the plan acquires the lock and completes.

---

### Cause Z: Unidentified

**Statement:** The state lock failure does not match any of the recognized patterns above and originates from a backend-specific bug, IAM permission change mid-operation, network partition affecting only the lock table, or unsupported backend configuration.

**Chain:**
- root: an unrecognized backend, permission, or network condition prevents normal lock acquisition or release
- D: Terraform reports a state lock failure that matches none of Causes A–E (points at Symptom Recognition)

**Indicators:**
- root: [Default] none of Causes A–E indicators match the observed evidence

**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the SME. For Terraform Cloud/Enterprise, open a support ticket with the workspace ID and the lock timestamp.

  ```bash
  TF_LOG=DEBUG terraform plan 2>&1 | tee terraform-debug.log
  grep -i "lock\|error\|fatal" terraform-debug.log
  ```

  **Risk:** low — gathering debug information only, no state changes. **Duration:** 5–10 minutes for log collection. **Verification:** confirm the debug log and full `Lock Info` block are attached to the escalation; re-run `terraform plan` once the underlying issue is addressed.

## Prevention

- **Serialize Terraform operations in CI/CD.** Never allow parallel runs against the same state. Use GitHub Actions `concurrency` groups, GitLab CI `resource_group`, Jenkins `disableConcurrentBuilds()`, or Terraform Cloud workspace queuing. With GitHub Actions, only one run waits per group by default: a newer run cancels the one already pending.

- **Set `-lock-timeout` on all CI Terraform commands** to handle brief contention from near-simultaneous pipeline triggers:

  ```bash
  terraform plan -lock-timeout=5m
  terraform apply -lock-timeout=5m -auto-approve
  ```

- **Set pipeline timeouts that exceed expected operation duration.** If a Terraform apply typically takes 15 minutes, set the CI job timeout to at least 30 minutes to prevent premature kills that leave orphaned locks.

- **Enable state file versioning for corruption recovery:**

  ```bash
  aws s3api put-bucket-versioning \
    --bucket my-terraform-state \
    --versioning-configuration Status=Enabled
  ```

- **Monitor for stale lock entries.** Create a scheduled job that reads each lock item (`LockID` without the `-md5` suffix) and alerts when the `Created` time in its `Info` attribute is over 1 hour old. A bare item count is not a signal: digest items are always present.

- **Always use remote state with locking enabled.** Local state files offer no cross-machine protection. Configure S3 (with `use_lockfile = true`, or a DynamoDB table on older versions), Azure Blob, GCS, or Terraform Cloud as the backend. S3 locking is opt-in: a bare S3 backend takes no lock.

## Sources

- [Terraform Language: State Locking](https://developer.hashicorp.com/terraform/language/state/locking) — Priority 1. Lock behavior, the multiple-writers warning, and when force-unlock may be used.
- [Terraform CLI: force-unlock Command](https://developer.hashicorp.com/terraform/cli/commands/force-unlock) — Priority 1. Syntax, flags, usage, safety warnings, and when force-unlock is appropriate.
- [Terraform Language: S3 Backend](https://developer.hashicorp.com/terraform/language/backend/s3) — Priority 1. DynamoDB lock table schema requirements (`LockID` string partition key), IAM/DynamoDB permissions, and backend configuration fields (`dynamodb_table`, `encrypt`, etc.).
- [Terraform CLI: init Command](https://developer.hashicorp.com/terraform/cli/commands/init) — Priority 1. `-lock-timeout` default (`0s`), `-reconfigure` and `-migrate-state`.
- [Terraform CLI: state push Command](https://developer.hashicorp.com/terraform/cli/commands/state/push) — Priority 1. Lineage and serial checks when restoring a state backup, and what `-force` disables.
- [Terraform source v1.9.8: S3 backend client](https://github.com/hashicorp/terraform/blob/v1.9.8/internal/backend/remote-state/s3/client.go) — Priority 1. `LockID` is `<bucket>/<key>`; the `-md5` digest item.
- [Terraform source v1.9.8: GCS backend state](https://github.com/hashicorp/terraform/blob/v1.9.8/internal/backend/remote-state/gcs/backend_state.go) — Priority 1. The lock is the `<prefix>/<workspace>.tflock` object.
- [Terraform Language: Backend Configuration](https://developer.hashicorp.com/terraform/language/backend) — Priority 1. General backend initialization, reconfiguration, and locking support across all backends.
