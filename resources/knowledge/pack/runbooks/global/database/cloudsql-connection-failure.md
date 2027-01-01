---
id: "cloudsql-connection-failure"
title: "GCP Cloud SQL connection refused or timed out from clients and Auth Proxy"
domain: database
service: gcp-cloud-sql
symptom_class: [connection_refused, timeout]
severity: high
scope: global
version: "1.0.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [cloud-sql, auth-proxy, authorized-networks, private-ip, max-connections, connection-refused]
difficulty: intermediate
---

## Symptom Recognition

- Client error: `could not connect to server: Connection refused` / `Is the server running on host ... and accepting TCP/IP connections on port 5432?`
- Client error: `psql: error: connection to server ... failed: Connection timed out`
- Cloud SQL Auth Proxy output: `failed to connect to instance: dial error: failed to dial (connection name = "...") ... dial tcp 10.x.x.x:3307: i/o timeout` (`Dial error` in older releases)
- Cloud SQL Auth Proxy output: `failed to get instance metadata` with `Error 403` (`notAuthorized`, or `Access Not Configured`)
- PostgreSQL log: `FATAL: remaining connection slots are reserved for non-replication superuser connections` (15 and earlier) or `... are reserved for roles with the SUPERUSER attribute` (16 and later)
- PostgreSQL log: `FATAL: sorry, too many clients already`
- MySQL client: `ERROR 1040 (HY000): Too many connections`

## Applicability

- Service: Cloud SQL for PostgreSQL or MySQL (public IP, private IP, or Private Service Connect).
- Access: `roles/cloudsql.client` IAM role (grants `cloudsql.instances.connect`); `roles/cloudsql.admin` or `roles/cloudsql.viewer` to read instance config.
- Tools: `gcloud` CLI (authenticated), `cloud-sql-proxy` v2.x, `psql` or `mysql` client, `telnet`/`nc`.
- Cloud SQL Admin API (`sqladmin.googleapis.com`) must be enabled in the project.

## Diagnostic Steps

### Step 1: Confirm the instance is RUNNABLE and read its IP config

```bash
gcloud sql instances describe INSTANCE_ID \
  --format="value(state, ipAddresses[].type, ipAddresses[].ipAddress, settings.ipConfiguration.ipv4Enabled, settings.ipConfiguration.authorizedNetworks[].value)"
```

Expected output: `RUNNABLE`, the type of each address (`PRIMARY` is the public one, `PRIVATE` the private one), the addresses in the same order, whether the public IP is enabled, and the authorized CIDR ranges.

### Step 2: Test raw TCP reachability to the database port

```bash
# Public IP clients use 5432 (PG) / 3306 (MySQL); the Auth Proxy dials the instance on 3307
telnet PUBLIC_OR_PRIVATE_IP 5432
```

Expected output: `Connected to ...`. `ping`/`traceroute` (ICMP) do NOT work with Cloud SQL and must not be used.

### Step 3: Run the Cloud SQL Auth Proxy in the foreground and read its stderr

```bash
./cloud-sql-proxy --port 5432 PROJECT_ID:REGION:INSTANCE_ID
```

Expected output: `[PROJECT_ID:REGION:INSTANCE_ID] Listening on 127.0.0.1:5432` and `The proxy has started successfully and is ready for new connections!`. The proxy dials the instance's public IP unless told otherwise: for an instance reached on its private IP add `--private-ip`, or the step fails with `instance does not have IP of type "PUBLIC"` whatever the state of the network.

### Step 4: Inspect active connection count against the configured limit

```sql
-- PostgreSQL: in a session that is already open, or through the proxy from Step 3
SELECT count(*) AS active, current_setting('max_connections')::int AS max_conn
FROM pg_stat_activity WHERE backend_type = 'client backend';
-- MySQL
SHOW GLOBAL STATUS LIKE 'Threads_connected';
SHOW VARIABLES LIKE 'max_connections';
```

Expected output: the number of client connections and the limit; a count at or near the limit indicates exhaustion. When every slot is taken no new session can be opened, and the server's error in Symptom Recognition is the evidence. `gcloud sql connect` is not used here: it authorizes your IP address on the instance for a short time.

### Step 5: Verify the proxy's identity may connect and the Cloud SQL Admin API is enabled

```bash
# Roles the identity holds on the project that contains the instance
gcloud projects get-iam-policy PROJECT_ID \
  --flatten="bindings[].members" \
  --filter="bindings.members:SERVICE_ACCOUNT_EMAIL" \
  --format="value(bindings.role)"
# Is the Cloud SQL Admin API enabled in that project?
gcloud services list --enabled --project=PROJECT_ID | grep sqladmin
```

Expected output: at least one of `roles/cloudsql.client`, `roles/cloudsql.editor`, `roles/cloudsql.admin` (or the legacy `roles/editor` / `roles/owner`), and a `sqladmin.googleapis.com` line. A role held through a group is listed under the group, not under this email.

## Causes

### Cause A: Client IP is not in the instance authorized networks
**Statement:** The client connects to the instance's public IP address from a source address that is in none of the instance's authorized networks, so the firewall on the instance does not accept the connection.
**Chain:**
- root: the client's public egress IP is absent from the instance's `authorizedNetworks` list
- s1: the local firewall on the instance that implements the list does not accept packets from that source
- s2: the client's TCP connect to the public IP on 5432 (3306 for MySQL) never completes
- D: connection timed out or refused (Symptom Recognition)
**Indicators:**
- root: [Step 1] the client dials the instance's public IP, and no `authorizedNetworks` value contains the client's egress IP.
- s2: [Step 2] `telnet PUBLIC_IP 5432` hangs from this client, and connects from a host whose address is on the list.
**Interventions:**
- **remediation** (root): the client's egress range has to be on the instance's authorized networks. That changes who may reach the database, and this runbook gives no command that changes authorized networks. Collect what the decision needs (read-only):

  ```bash
  # The list as it is now
  gcloud sql instances describe INSTANCE_ID \
    --format="json(settings.ipConfiguration.authorizedNetworks)"
  ```

  The change, in words: `gcloud sql instances patch --authorized-networks` with the client's egress CIDR. The value given replaces the existing list, so it has to carry every current entry plus the new one; a range left out loses its access. Risk: the database port becomes reachable over the internet from every address in the added range, and `0.0.0.0/0` opens it to any client. The instance's owner and the owner of its network security policy decide and make the change; its undo is the same command with the earlier list. **Verification:** Step 1 shows the new range and Step 2 prints `Connected to`.
- **mitigation** (s1): connect through the Cloud SQL Auth Proxy. It connects to port 3307 of the instance with a certificate it gets from the Cloud SQL Admin API, and the public IP does not need an authorized-network entry for it. The caller needs a role with `cloudsql.instances.connect` and outbound TCP 443 and 3307.

  ```bash
  ./cloud-sql-proxy --port 5432 PROJECT_ID:REGION:INSTANCE_ID
  ```

  **Risk:** none to the instance; clients that connect directly still fail. **Duration:** until the instance's owner has settled the authorized networks. **Verification:** Step 3 prints `ready for new connections` and `psql -h 127.0.0.1 -p 5432` connects.

### Cause B: Auth Proxy lacks IAM permission or the Admin API is disabled
**Statement:** The identity the Cloud SQL Auth Proxy runs as has no role with `cloudsql.instances.connect` on the instance's project, or the Cloud SQL Admin API is not enabled there, so the proxy cannot fetch the instance's metadata and certificate.
**Chain:**
- root: proxy identity without `cloudsql.instances.connect`, or `sqladmin.googleapis.com` not enabled
- s1: the proxy's call to the Cloud SQL Admin API is answered with HTTP 403
- s2: the proxy has no instance metadata or ephemeral certificate and never dials the instance
- D: connections through the proxy fail (Symptom Recognition)
**Indicators:**
- root: [Step 5] the proxy's identity holds none of the Cloud SQL Client, Editor or Admin roles (nor the legacy Editor or Owner role), or `sqladmin.googleapis.com` is not in the enabled list.
- s1: [Step 3] the proxy's output has `failed to get instance metadata` with `Error 403`: `notAuthorized` for a missing role, `Access Not Configured` for the disabled API. It has no `dial tcp ...:3307` timeout: the proxy fails before it dials.
**Interventions:**
- **remediation** (root): when Step 5 shows the Cloud SQL Admin API is not enabled, enable it. This turns the API on for the whole project and grants nobody access; the project's owner decides.

  ```bash
  gcloud services enable sqladmin.googleapis.com --project=PROJECT_ID
  ```

  **Verification:** Step 5 lists `sqladmin.googleapis.com` and the proxy's output no longer has `Access Not Configured`.
- **remediation** (root): when Step 5 shows no role, the proxy's identity needs one that includes `cloudsql.instances.connect` on the project that holds the instance; Cloud SQL Client (`roles/cloudsql.client`) is the narrowest predefined one. This runbook gives no command that grants a role: a grant lets that identity connect to every Cloud SQL instance in the project, so the owner of the project's IAM policy decides and makes it, with Step 5's output and the proxy's 403 line as the evidence. **Verification:** Step 5 lists the role and Step 3 prints `ready for new connections`.
- **defensive_fix** (s2): name the proxy's credentials explicitly, so it cannot start under whichever Application Default Credentials the host happens to hold.

  ```bash
  ./cloud-sql-proxy --credentials-file PATH_TO_KEY_FILE --port 5432 PROJECT_ID:REGION:INSTANCE_ID
  ```

  A service account key file is a long-lived secret: keep it readable by the proxy's user only. On Google Cloud, a service account attached to the workload needs no key file. **Verification:** Step 3 prints `ready for new connections` and no `failed to get instance metadata` line appears.

### Cause C: Private IP path broken — outbound firewall or VPC peering routes missing
**Statement:** The client cannot reach the instance's private IP address: an egress firewall rule blocks the port, the VPC Network Peering to Cloud SQL is not active, or the client subnet's route is not exchanged over it, so the connection times out.
**Chain:**
- root: egress to the instance's private IP is blocked by a firewall rule, or the peering is not `ACTIVE` or does not carry the client subnet's route
- s1: packets to the instance's private IP are dropped inside the VPC
- s2: the TCP handshake to port 5432/3306 (direct) or 3307 (Auth Proxy) never completes
- D: connection timed out (Symptom Recognition)
**Indicators:**
- root: the client dials the instance's private address ([Step 1] type `PRIVATE`), and the commands below show a peering state other than `ACTIVE`, no exchanged route for the client's subnet, or an egress deny rule that covers the port.
- s2: [Step 2] `telnet PRIVATE_IP 5432` hangs; [Step 3] the proxy, started with `--private-ip`, logs `failed to dial` with `dial tcp PRIVATE_IP:3307: i/o timeout`.
**Interventions:**
- **remediation** (root): find where the path breaks (read-only), then hand the change to the VPC's network owner.

  ```bash
  # Peerings of the client's VPC and their state
  gcloud compute networks peerings list --network=NETWORK --project=PROJECT_ID
  # Routes this VPC sends over the peering to Cloud SQL
  gcloud compute networks peerings list-routes PEERING_NAME \
    --network=NETWORK --region=REGION --direction=OUTGOING --project=PROJECT_ID
  # Egress rules of the client's VPC
  gcloud compute firewall-rules list --project=PROJECT_ID \
    --filter="network:NETWORK AND direction=EGRESS"
  ```

  The change, in words, is one of: an egress allow for TCP 3307 (Auth Proxy) or the database port (direct) to the instance's private IP; a peering brought back to `ACTIVE`; for a client subnet on privately used public IP addresses only, subnet routes with public IP exported on the peering to Cloud SQL; for a client on any non-RFC 1918 address, its range added to the instance's authorized networks. Each widens what the VPC or the instance accepts. The VPC's network owner decides and makes the change. This runbook gives no command that creates a firewall rule or changes a peering, a route or the authorized networks. **Verification:** Step 2 against the private IP prints `Connected to`, and Step 3 with `--private-ip` prints `ready for new connections`.
- **defensive_fix** (s1): keep the egress rule for TCP 3307 and the peering to Cloud SQL in the network's infrastructure code, so a later firewall change shows in review. The VPC's network owner makes that change too. **Verification:** the rule and the peering are in the repository, and the three commands above match it.

### Cause D: Connection slots exhausted — max_connections limit reached
**Statement:** The number of established sessions has reached the instance's `max_connections` limit, so the database refuses new logins until existing connections are released.
**Chain:**
- root: open connections reached the `max_connections` limit
- s1: the server rejects new logins (PostgreSQL keeps its last slots for superusers)
- D: new client connections refused (Symptom Recognition)
**Indicators:**
- root: [Step 4] `active` count is at or near `max_conn`.
- s1: [Symptom] Step 2 prints `Connected to`, and the server answers `FATAL: sorry, too many clients already` or `remaining connection slots are reserved ...` (PostgreSQL), or `ERROR 1040 (HY000): Too many connections` (MySQL).
**Interventions:**
- **remediation** (root): put a connection pooler in front of the database; raise `max_connections` only when the instance's memory allows it.

  ```bash
  # Read-only: the flags set now
  gcloud sql instances describe INSTANCE_ID --format="json(settings.databaseFlags)"
  # Every flag from that output, plus the new max_connections
  gcloud sql instances patch INSTANCE_ID \
    --database-flags=EXISTING_FLAG=VALUE,max_connections=NEW_VALUE
  ```

  `--database-flags` overwrites all flags previously set: a flag left out goes back to its default, so do not run the patch when the first output cannot be read. The change restarts the instance, which ends every open connection, and read replicas whose value is lower or unset. The default depends on instance memory, so take `NEW_VALUE` above Step 4's `max_conn`. The instance's owner decides the value and the time of the restart. Undo: the same patch with the earlier list (a second restart). **Verification:** Step 4 shows the new `max_conn` with `active` below it.
- **mitigation** (s1): free slots by ending PostgreSQL sessions idle for more than 10 minutes, once the application's owner has seen the list.

  ```sql
  -- Read-only: the sessions the second statement ends
  SELECT pid, usename, client_addr, state_change
  FROM pg_stat_activity
  WHERE state = 'idle' AND (now() - state_change) > interval '10 minutes'
    AND backend_type = 'client backend';
  -- Ends them; not run without the owner's agreement to that list
  SELECT pg_terminate_backend(pid)
  FROM pg_stat_activity
  WHERE state = 'idle' AND (now() - state_change) > interval '10 minutes'
    AND backend_type = 'client backend';
  ```

  It needs an open session and a role that is a member of each target's role or has `pg_signal_backend`. **Risk:** an `idle` session waits for a command and has no open transaction, so no uncommitted work is lost; its client gets a broken connection and loses session state (temporary tables, prepared statements). A session that turned idle between the two statements is ended too. **Duration:** the slots fill again until the leak is fixed. **Verification:** Step 4 shows `active` lower; new connections succeed.

### Cause Z: Unidentified
**Statement:** The connection failure is not explained by authorized networks, the proxy's IAM role or the Admin API, the private IP path, or the connection limit after the diagnostic steps; the root cause is not yet identified.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the database SME.

  ```bash
  gcloud sql instances describe INSTANCE_ID > cloudsql_snapshot.txt
  gcloud sql operations list --instance=INSTANCE_ID --limit=10 >> cloudsql_snapshot.txt
  # Server log of the last day: postgres.log for PostgreSQL, mysql.err for MySQL
  gcloud logging read \
    "resource.type=cloudsql_database AND logName=projects/PROJECT_ID/logs/cloudsql.googleapis.com%2Fpostgres.log" \
    --project=PROJECT_ID --freshness=1d --limit=50 >> cloudsql_snapshot.txt
  ```

  Add the output of the proxy from Step 3 by hand: the proxy runs until it is stopped, so it is not part of this capture. **Risk:** none (read-only capture). **Duration:** n/a. **Verification:** `cloudsql_snapshot.txt` contains instance state, recent operations and server logs; attach it and the proxy's output to the escalation.

## Prevention

- Always connect via the Cloud SQL Auth Proxy or a language Connector so credentials and TLS are managed and you avoid authorized-network churn.
- Front the database with a connection pooler (PgBouncer / Cloud SQL Managed Connection Pooling) and size `max_connections` to instance memory; alert when `active/max_connections` exceeds 0.8.
- Grant `roles/cloudsql.client` to the workload service account (not broad admin) and keep `sqladmin.googleapis.com` enabled in CI/Terraform.
- For private IP, keep the peering to Cloud SQL and the egress rule for `tcp:3307` that the network owner approved in Terraform, so a later network change shows in review.
- Implement client retry with exponential backoff and jitter, and close connections properly. On Compute Engine clients, where connections time out after 10 minutes of inactivity, set TCP keepalive (`net.ipv4.tcp_keepalive_time = 60`) to keep long-lived idle connections alive.

## Sources

- [Diagnose issues](https://docs.cloud.google.com/sql/docs/postgres/diagnose-issues) — entry point confirming connection issues route to the debugging/troubleshooting guides.
- [Diagnose issues](https://docs.cloud.google.com/sql/docs/mysql/diagnose-issues) — MySQL diagnose index; authorized networks, private IP, Auth Proxy, pooling references.
- [Debugging connectivity](https://docs.cloud.google.com/sql/docs/postgres/debugging-connectivity) — telnet 3307/5432 checks, ICMP unsupported, pg_stat_activity, peering route export, keepalive sysctl.
- [Troubleshooting](https://docs.cloud.google.com/sql/docs/postgres/troubleshooting) — connectivity error strings (Connection refused, Aborted connection, cert errors), max_connections on replicas, authorized-network notes.
- [Authorize networks](https://docs.cloud.google.com/sql/docs/postgres/authorize-networks) — `gcloud sql instances patch --authorized-networks` syntax, CIDR rules, implicit RFC 1918 ranges.
- [Connect auth proxy](https://docs.cloud.google.com/sql/docs/postgres/connect-auth-proxy) — cloud-sql-proxy v2 install/invocation, `--port`/`--credentials-file`, `roles/cloudsql.client`, `gcloud services enable sqladmin.googleapis.com`, IAM binding command.
- [Debugging connectivity](https://docs.cloud.google.com/sql/docs/debugging-connectivity) — outbound firewall must allow port 3307 to the instance.
- [About the Cloud SQL Auth Proxy](https://docs.cloud.google.com/sql/docs/postgres/sql-proxy) — ports 443 and 3307, no authorized-network entry needed for the public IP, roles that include `cloudsql.instances.connect`.
- [Configure database flags](https://docs.cloud.google.com/sql/docs/postgres/flags) — `--database-flags` overwrites all flags previously set; `max_connections` defaults by memory, restart and replica behaviour.
- [Cloud SQL Auth Proxy README](https://github.com/GoogleCloudPlatform/cloud-sql-proxy/blob/main/README.md) — public IP by default, `--private-ip`, `--credentials-file`.
- [Cloud SQL Go connector errors](https://github.com/GoogleCloudPlatform/cloud-sql-go-connector/blob/main/errtype/errors.go) — the proxy's `dial error: failed to dial` and `failed to get instance metadata` strings come from this library.
- [pg_stat_activity](https://www.postgresql.org/docs/current/monitoring-stats.html) — session states (`idle`, `idle in transaction`) and `backend_type`.
- [Server signaling functions](https://www.postgresql.org/docs/current/functions-admin.html) — `pg_terminate_backend` and who may call it.
