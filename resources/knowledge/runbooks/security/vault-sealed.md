---
id: "vault-sealed"
title: "HashiCorp Vault Sealed or Unavailable: Auto-Unseal, Raft Quorum, Token/Lease, and Policy Failures"
domain: security
service: hashicorp-vault
symptom_class: [service_unavailable, auth_failure]
severity: critical
scope: global
version: "1.0.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [vault-sealed, auto-unseal, raft-quorum, permission-denied, lease-expiry, kms]
difficulty: advanced
---

## Symptom Recognition

- `vault status` reports `Sealed   true`; `vault status` exit code is `2`.
- API/CLI requests fail with HTTP 503 and: `Vault is sealed`.
- Auto-unseal node stays sealed after start; server log shows: `failed to unseal core` with `failed to decrypt encrypted stored keys` or `fetching stored unseal keys failed`.
- A Raft node answers requests with HTTP 500: `local node not active but active cluster node not found`.
- Reads/writes return HTTP 403 with: `1 error occurred: * permission denied`.
- Renewals fail: `permission denied` on `auth/token/renew-self`; expired-token requests return `invalid token` / `permission denied`.
- `vault status` shows `HA Mode   standby` on every node (no active leader).

## Applicability

- Vault 1.3.0+ (Integrated Storage / Raft), CLI 1.8+ for full `vault status` Raft fields.
- Storage: Integrated Storage (Raft) clusters; auto-unseal via AWS KMS, Azure Key Vault, GCP Cloud KMS, or Transit.
- Access required: a valid root or admin token for `vault token capabilities` / `vault operator raft`; unseal/recovery key shares for Shamir; OS-level access to the Vault host and server config (`seal "..."` stanza).
- Tools: `vault` CLI, shell access to the Vault host, `VAULT_ADDR` set (e.g. `export VAULT_ADDR=https://127.0.0.1:8200`).

## Diagnostic Steps

### Step 1: Check seal and HA state

```bash
vault status
```

Expected output:

```
Key                     Value
---                     -----
Seal Type               shamir
Initialized             true
Sealed                  false
Total Shares            5
Threshold               3
Storage Type            raft
HA Enabled              true
HA Mode                 active
Raft Committed Index    52
Raft Applied Index      52
```

Note `Sealed`, `Seal Type`, `HA Mode`, and, on a sealed node, `Unseal Progress`. Exit code `0` = unsealed, `2` = sealed, `1` = error.

### Step 2: Inspect server startup logs for seal errors

```bash
journalctl -u vault --no-pager -n 200 | grep -iE "unseal|seal|stored keys|kms"
```

Expected output: no `failed to unseal core`, `failed to decrypt encrypted stored keys` or `fetching stored unseal keys failed` lines on a healthy node; their presence indicates an auto-unseal mechanism failure, and the text after them is the provider's own error. The `journalctl` and `systemctl` commands in this runbook assume the unit is named `vault`; put your unit's name in its place.

### Step 3: List Raft peers and identify the leader

```bash
vault operator raft list-peers
```

Expected output:

```
Node       Address            State     Voter
----       -------            -----     -----
node1      10.0.0.10:8201     leader    true
node2      10.0.0.11:8201     follower  true
node3      10.0.0.12:8201     follower  true
```

A healthy cluster shows exactly one `leader` and a voter majority alive.

### Step 4: Test token validity and effective capabilities

```bash
vault token lookup
vault token capabilities secret/data/myapp
```

Expected output: `vault token lookup` returns a positive `ttl` and a future `expire_time`; `vault token capabilities`, which without a token argument checks the locally authenticated token, lists `read` (or the required verbs) for the path, not `deny`. A token that is expired, revoked or invalid gets `permission denied` from the lookup itself. The lookup's output contains the token itself: do not paste it into a ticket or a chat.

## Causes

### Cause A: Auto-unseal mechanism (KMS/Transit) unreachable or misconfigured
**Statement:** The configured auto-unseal provider (AWS KMS, Azure Key Vault, GCP Cloud KMS, or Transit) is unreachable, its key reference is wrong, or the node lacks the credentials to call it, so Vault cannot decrypt its stored keys at startup and stays sealed.
**Chain:**
- root: auto-unseal provider call fails (bad key id, missing credentials or permission, or no network path to the provider)
- s1: Vault cannot decrypt the stored keys during core unseal
- s2: node remains sealed and refuses requests
- D: Vault sealed / unavailable (Symptom Recognition)
**Indicators:**
- root: [Step 2] log contains `failed to decrypt encrypted stored keys` or `fetching stored unseal keys failed`, followed by the provider's own error (access denied, key not found, timeout)
- s1: [Step 2] log contains `failed to unseal core`
- s2: [Step 1] `vault status` shows `Sealed   true` with a `Seal Type` that is not `shamir` (the type of the configuration's `seal` stanza, such as `awskms`)
**Interventions:**
- **remediation** (root): restore the provider, then restart the sealed node so that it tries again. Compare the `seal` stanza in the server configuration (for `awskms`: `kms_key_id`, `region`) with the key that exists, and test the network path to the provider from the node. Giving the node's identity back its permission on the key is a grant: the key's owner decides and makes it, and this runbook gives no command that changes a key policy or IAM.

  ```bash
  # On the sealed node only
  systemctl restart vault
  journalctl -u vault --no-pager -n 50 | grep -iE "unseal|seal|stored keys"
  vault status
  ```

  Restart only a node that Step 1 shows sealed: it serves nothing, so nothing is interrupted. An unsealed node restarted while the provider is down comes back sealed. **Verification:** Step 1 shows `Sealed   false` and exit code `0`.
- **mitigation** (s1): keep every node that is still unsealed running, and do not restart it, until the provider is back. There is no way to unseal without the provider: recovery keys cannot decrypt the root key, and a seal migration to Shamir needs the old seal to be available. This runbook gives no command that migrates the seal. **Risk:** None from waiting; the sealed nodes stay out of service. **Duration:** Until the provider answers again. **Verification:** Step 1 on the unsealed nodes still shows `Sealed   false`.

### Cause B: Raft quorum lost (no voter majority / no leader)
**Statement:** A majority of Raft voter peers are down or unreachable, so Integrated Storage cannot elect a leader and surviving nodes cannot transition to active, leaving the cluster unavailable.
**Chain:**
- root: voter-majority of Raft peers offline/unreachable (e.g. 2 of 3 voters down)
- s1: no Raft leader can be elected
- s2: surviving node stays standby and cannot serve reads or writes
- D: Vault unavailable (Symptom Recognition)
**Indicators:**
- root: [Step 1] run against each node: fewer than a majority of the voters answer unsealed (a voter that answers `Sealed   true` counts as missing: what to fix on it is its seal, a failing auto-unseal or Shamir shares not yet supplied); [Step 3] names the voters while a leader exists, and returns an error once none does
- s1: [Step 1] every node that answers reports `Sealed   false` and `HA Mode   standby` (no `active`)
- s2: [Symptom] requests return HTTP 500 `local node not active but active cluster node not found`
**Interventions:**
- **remediation** (root): bring the failed voters back until a majority runs. A node that was a member keeps its Raft data and reconnects to the cluster once it is started with the same host address and unsealed; `vault operator raft join` is not used for it (it joins a new node with empty storage and needs an existing member).

  ```bash
  # On each failed voter
  systemctl start vault
  vault status        # unseal it if Sealed is true
  # On any node, once a majority is up
  vault operator raft list-peers
  ```

  **Verification:** Step 3 shows one `leader` and a majority of voters; Step 1 shows one node with `HA Mode   active`.
- **mitigation** (s1): when a majority of the voters is lost for good, the vendor's last resort is a `raft/peers.json` file on a surviving node, which overwrites the Raft peer list so that node can elect itself. This runbook gives no command that writes `raft/peers.json`. Collect for the decision (read-only): Step 1 from every node that still answers, with its `Raft Committed Index` and `Raft Applied Index`, and the `storage "raft"` path from the server configuration. **Risk:** the recovery can cause uncommitted Raft log entries to be implicitly committed, and a server left out of the file must really have failed and never rejoin with its old data; HashiCorp says to use it only after an outage where no other option is available. The owner of the Vault cluster decides and follows HashiCorp's "Recover from lost quorum" procedure. **Duration:** Until the owner has rebuilt the cluster to full size. **Verification:** Step 3 on the recovered node lists it as `leader`.

### Cause C: Token expired or lacks policy capabilities (permission denied)
**Statement:** The client token has expired, was revoked or is otherwise invalid, or its policies do not grant the required capability on the path, so Vault answers 403 even though the cluster is unsealed and healthy.
**Chain:**
- root: token past its TTL, revoked or invalid, or its policies omit the capability for the requested path
- s1: Vault authorization check denies the operation
- s2: client request returns 403 permission denied
- D: auth_failure for the caller (Symptom Recognition)
**Indicators:**
- root: [Step 4] `vault token lookup` is itself refused with `permission denied` (an expired, revoked or invalid token; the API body also carries `invalid token`), or it succeeds and `vault token capabilities` returns `deny` for the path
- s2: [Symptom] the request returns `1 error occurred: * permission denied` while [Step 1] shows `Sealed   false`
**Interventions:**
- **remediation** (root): when the token is refused, authenticate again. The login prompts for the password; never put a password or a token on the command line.

  ```bash
  vault login -method=userpass username=appuser
  ```

  **Verification:** Step 4: `vault token lookup` shows a positive TTL.
- **remediation** (root): when the token is valid and the path is `deny`, a policy attached to the token has to grant the capability (for a renewable token also `update` on `auth/token/renew-self`). This runbook gives no command that writes a policy: uploading a policy under an existing name replaces that policy for every token that carries it, and the new rule changes who may read what. The owner of the policy decides and makes the change. Collect for them (read-only):

  ```bash
  vault token lookup              # the token's policies; the output also holds the token itself: pass on the policies only
  vault policy read POLICY_NAME   # what each one grants now
  vault token capabilities secret/data/myapp
  ```

  **Verification:** Step 4: `vault token capabilities` lists the needed capability, not `deny`.
- **defensive_fix** (s1): renew a renewable token before it expires. The command renews the current token once; an application should renew through Vault Agent auto-auth or its client library.

  ```bash
  vault token renew -increment=24h
  ```

  The renewal fails when the token is not renewable or has already expired. **Verification:** `vault token lookup` shows the extended `expire_time`.

### Cause D: Vault sealed by restart with Shamir keys not yet supplied
**Statement:** A Shamir-sealed node restarted and no operator has submitted the threshold of unseal key shares, so Vault is initialized but sealed and serving no requests.
**Chain:**
- root: node restarted with Shamir seal and unseal threshold not yet met
- s1: root key never reconstructed in memory
- s2: node stays sealed
- D: Vault sealed / unavailable (Symptom Recognition)
**Indicators:**
- root: [Step 1] `vault status` shows `Seal Type   shamir`, `Initialized   true`, `Sealed   true`, and `Unseal Progress` below `Threshold`; [Step 2] the log has no `failed to unseal core` line
- s2: [Symptom] API requests return `Vault is sealed`
**Interventions:**
- **remediation** (root): Submit unseal key shares on the sealed node until the threshold is reached (each key holder runs the command with their share, in any order). Run it with no argument so that it prompts for the key: a key given as an argument stays in the shell history.

  ```bash
  vault operator unseal
  vault operator unseal
  vault operator unseal
  ```

  **Verification:** Re-run Step 1; `Sealed   false` and exit code `0` (`Unseal Progress` is shown only while the node is sealed).
- **defensive_fix** (root): auto-unseal removes the manual step after a restart. This runbook gives no command that migrates the seal. In words: a `seal` stanza is added to the server configuration, Vault is restarted, and the key holders run `vault operator unseal -migrate` with their shares. It cannot be done without downtime, and HashiCorp says to make a backup first. Afterwards the unseal keys are recovery keys, which cannot unseal: the cluster starts only while the KMS key exists and is reachable, so whoever controls that key controls unsealing. The owner of the Vault cluster and the owner of the key decide. **Verification:** after their migration, a restarted node shows `Sealed   false` in Step 1 without operator interaction.

### Cause Z: Unidentified
**Statement:** Vault is sealed or unavailable but none of the above root causes is confirmed by the diagnostics; an unmodeled condition (corrupted storage, partial network partition, version-specific bug) is in play.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): Capture a full diagnostic snapshot and escalate to the Vault SME / platform on-call.

  ```bash
  umask 077   # files this shell creates from here on are readable by the operator only
  vault status > /tmp/vault-status.txt 2>&1
  vault operator raft list-peers > /tmp/vault-peers.txt 2>&1
  vault debug -interval=1m -duration=10m -output=/tmp/vault-debug.tar.gz
  journalctl -u vault --no-pager -n 1000 > /tmp/vault-journal.txt
  ```

  **Risk:** `vault debug` runs for the whole `-duration` and collects metrics, configuration, host information and profiling data as far as the token allows: keep the archive readable by the operator only and review it before sharing. From a sealed node it collects only what that node can give; run it against an unsealed node too when one exists. **Duration:** Run once, then escalate immediately while the cluster is impaired. **Verification:** Snapshot files exist and are attached to the incident; SME has acknowledged.

## Prevention

- Auto-unseal: alert on the Vault `vault.core.unseal` and seal-provider error logs; monitor IAM/KMS key validity and KMS endpoint reachability from every node.
- Raft quorum: run an odd number of voters (3 or 5), spread across failure domains; alert on `vault operator raft autopilot state` `Healthy false` and on any node where `HA Mode` is `standby` cluster-wide for >60s.
- Snapshots: schedule `vault operator raft snapshot save` regularly so quorum loss is recoverable without `peers.json` surgery.
- Tokens/leases: grant `auth/token/renew-self` to renewable tokens and run Vault Agent auto-auth so app tokens renew before TTL expiry; alert on rising 403 rates in the audit log.
- Seal safety: never delete the KMS key while a cluster depends on it; keep recovery keys offline and test a seal migration in staging.

## Sources

- [Troubleshooting vault](https://developer.hashicorp.com/vault/tutorials/monitoring/troubleshooting-vault) — exact CLI commands (`vault status`, `vault operator unseal`, `vault operator raft list-peers`, `vault token capabilities`), permission-denied and missing-token error strings, `vault debug` package.
- [Seal](https://developer.hashicorp.com/vault/docs/concepts/seal) — Shamir vs auto-unseal, recovery vs unseal keys, `-migrate` flag, why a node is sealed after restart, KMS dependency warning.
- [Status](https://developer.hashicorp.com/vault/docs/commands/status) — exact `vault status` field layout (Raft Committed/Applied Index, HA Mode) and exit codes (0 unsealed, 1 error, 2 sealed).
- [Awskms](https://developer.hashicorp.com/vault/docs/configuration/seal/awskms) — AWS KMS seal stanza fields (`kms_key_id`, `region`) and failure modes for `failed to decrypt encrypted root key`.
- [Raft](https://developer.hashicorp.com/vault/docs/commands/operator/raft) — `vault operator raft list-peers` / `join` output (Node, Address, State leader/follower, Voter) and quorum semantics.
- [Tokens](https://developer.hashicorp.com/vault/docs/concepts/tokens) — a revoked, expired or invalid token gets 403 with `invalid token` and `permission denied`.
- [operator unseal](https://developer.hashicorp.com/vault/docs/commands/operator/unseal) — prompting for the key, `-migrate`, `-reset`.
- [Integrated Storage](https://developer.hashicorp.com/vault/docs/concepts/integrated-storage) — quorum, and the risk of manual recovery with `raft/peers.json`.
- [Recover from lost quorum](https://developer.hashicorp.com/vault/tutorials/raft/raft-lost-quorum) — the vendor's `peers.json` procedure.
- [Vault source: seal_autoseal.go](https://github.com/hashicorp/vault/blob/main/vault/seal_autoseal.go) — the `failed to decrypt encrypted stored keys` log text.
