---
id: "datadog-agent-no-metrics"
title: "Datadog Agent Running but No Metrics Reaching Datadog"
domain: application
service: datadog
symptom_class: [service_unavailable, data_loss]
severity: high
scope: global
version: "1.0.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [datadog-agent, no-metrics, invalid-api-key, dd-site, forwarder-dropped, missing-tags]
difficulty: intermediate
---

## Symptom Recognition

- Host is silent in Datadog: no data in **Metrics Explorer** for `system.cpu.*` / `system.mem.*`, host absent from the **Infrastructure List** or shown grey/`???`.
- `datadog-agent status` Forwarder section shows `Errors` incrementing and/or `DroppedOnInput` / `Dropped` greater than 0.
- Agent log (`/var/log/datadog/agent.log`) contains:
  - `API Key invalid, dropping transaction` (newer Agents: `API Key invalid (403 response), dropping transaction`)
  - `error while sending transaction, rescheduling it`
  - `the forwarder dropped transactions`
- API Keys subsection of status: `API key ending with xxxxx: API Key invalid`.
- Integration is under "Running Checks" but its metrics never appear, or the check shows `[ERROR]` with a Python traceback.
- Metrics arrive but are missing expected `env`/`service`/`host`/container tags, so dashboards and monitors scoped by tag are empty.

## Applicability

- Datadog Agent v6 / v7 (checked against 6.53, 7.40, 7.50 and the current 7.87), as a host install, in Docker or in Kubernetes. The `grep`, `sed`, `sudoedit` and `systemctl` commands below are for a host install; in Docker or Kubernetes change the Agent's environment or Helm values and redeploy.
- Access: shell on the host (or `kubectl exec` / `docker exec` into the Agent container) and permission to run `datadog-agent` and restart the service (`root` or `sudo`).
- Ability to edit `/etc/datadog-agent/datadog.yaml` and integration files under `/etc/datadog-agent/conf.d/`, or set Agent environment variables (`DD_API_KEY`, `DD_SITE`, `DD_TAGS`).
- Outbound HTTPS (443) egress from the host to the Datadog intake for the configured site.

## Diagnostic Steps

### Step 1: Show overall Agent status and the Forwarder section

```bash
sudo datadog-agent status
# Container: docker exec -it datadog-agent agent status
# Kubernetes: kubectl exec -it <datadog-agent-pod> -- agent status
```

Expected output: a `Forwarder` block listing `Transactions` (`Success`, `Errors`, `Dropped`, `DroppedOnInput`, `Retried`, `RetryQueueSize`) and an `API Keys` block showing each key's validity.

### Step 2: Check the configured site and API key validity

```bash
sudo datadog-agent config | grep -E "^(site|dd_url|api_key):"
sudo datadog-agent status | grep -A6 "API Keys"
```

Expected output: `site:` printing the configured site, and an API Keys line such as `API key ending with xxxxx: API Key valid`. No `site:` line, or an empty value, means the default `datadoghq.com` (newer Agents print only the settings that differ from the default; `datadog-agent config --all` prints all). `api_key:` is printed scrubbed.

### Step 3: Run the live connectivity test to the intake

```bash
sudo datadog-agent diagnose
# Agent 7.48 / 6.48 and later (connectivity is one suite of diagnose; -v also lists the checks that passed):
sudo datadog-agent diagnose -v --include connectivity-datadog-core-endpoints
# Agent 7.38 to 7.47 only (the sub-command was removed in 7.48):
# sudo datadog-agent diagnose datadog-connectivity
```

Expected output: with `-v`, one `PASS` line per endpoint of the configured site; without `-v` only the failures and a summary are listed. A failure prints the endpoint plus the underlying network or TLS error.

### Step 4: Inspect a specific integration check for runtime errors

```bash
sudo datadog-agent configcheck
sudo -u dd-agent datadog-agent check <CHECK_NAME>   # as the Agent's own user, so with its permissions
```

Expected output: `configcheck` lists each loaded instance; `check` prints collected `Metrics`, an `Instance ID: ... [OK]` line, and emitted series — or a Python traceback / `[ERROR]` if the check fails.

### Step 5: Inspect host and container tags attached to metrics

```bash
sudo datadog-agent status | grep -A20 "Hostname"
sudo datadog-agent tagger-list
# Tag settings in the file (host install); nothing printed = none set there
sudo grep -n -E '^(tags|[a-z_]*labels_as_tags):' /etc/datadog-agent/datadog.yaml
# Container: the same settings are environment variables
# docker exec datadog-agent env | grep -E '^DD_(TAGS|[A-Z_]*LABELS_AS_TAGS)='
```

Expected output: the host's tags in the `Hostnames` section and, per container, the resolved tag set (`env`, `service`, `image_name`, custom labels). Missing expected tags appear as an empty or short list.

## Causes

### Cause A: Invalid or wrong-org API key
**Statement:** The `api_key` in `datadog.yaml` (or `DD_API_KEY`) is malformed, revoked, or belongs to a different Datadog organization, so the intake rejects every forwarder transaction.
**Chain:**
- root: API key is invalid or belongs to the wrong org
- s1: intake returns 403 and the forwarder drops the transaction at once, without a retry
- s2: forwarder `Dropped` increments for every payload
- D: no metrics reach Datadog
**Indicators:**
- root: [Step 2] API Keys section prints `API Key invalid` for the configured key, and Step 2's `site:` is the org's site (a valid key sent to the wrong site reads invalid too: Cause B)
- s1: [Step 1] agent.log shows `API Key invalid, dropping transaction` (newer Agents: `API Key invalid (403 response), dropping transaction`)
- s2: [Step 1] Forwarder `Dropped` is greater than 0 and climbing (a 403 is not counted in `Errors`, which counts failed sends that are retried, as in Cause C)
- D: [Symptom] host absent from Infrastructure List
**Interventions:**
- **remediation** (root): replace the key with a valid one from the correct org's *Organization Settings > API Keys*, then restart.

  ```bash
  sudo cp -p /etc/datadog-agent/datadog.yaml /etc/datadog-agent/datadog.yaml.bak-$(date +%s)   # the copy holds the old key: remove it when done
  sudoedit /etc/datadog-agent/datadog.yaml   # set api_key: in the editor; never type the key on a command line (shell history, process list)
  # Container: change DD_API_KEY in the secret the Agent's deployment reads, and redeploy.
  # The restart stops collection for some seconds and discards the payloads in the in-memory retry queue; the host's owner agrees.
  sudo systemctl restart datadog-agent
  ```

  **Verification:** re-run Step 2; `API Keys` shows `API Key valid` and Step 1 Forwarder `Dropped` stops climbing.

### Cause B: Wrong Datadog site (DD_SITE)
**Statement:** The `site` / `DD_SITE` value does not match the org's actual Datadog site (e.g. EU org left on the default `datadoghq.com`), so the Agent ships to an intake where its key is unknown.
**Chain:**
- root: configured site does not match the org's real site
- s1: forwarder targets the wrong intake URL whose org rejects the key
- s2: transactions fail authentication and are dropped
- D: no metrics reach Datadog
**Indicators:**
- root: [Step 2] `site:` value differs from the org's site (e.g. `datadoghq.com` for an EU `datadoghq.eu` org)
- s1: [Step 3] connectivity diagnose targets `api.<wrong-site>` and the key fails there
- D: [Symptom] no data in Metrics Explorer
**Interventions:**
- **remediation** (root): set the one top-level `site:` key to the org's site parameter `<SITE>` (`datadoghq.com`, `us3.datadoghq.com`, `us5.datadoghq.com`, `datadoghq.eu`, `ap1.datadoghq.com`, `ap2.datadoghq.com`, `uk1.datadoghq.com`, `ddog-gov.com`, `us2.ddog-gov.com`) and restart. Edit the file by hand: newer `datadog.yaml` files hold a second, commented `site:` line in another section, and a pattern edit would rewrite both or, where a wrong site is already set, neither. In a container set `DD_SITE` in the Agent's deployment instead. The restart stops collection for some seconds and discards the payloads waiting in the in-memory retry queue.

  ```bash
  sudo grep -n -E '^[#[:space:]]*site:' /etc/datadog-agent/datadog.yaml   # every site line, commented or not
  sudo cp -p /etc/datadog-agent/datadog.yaml /etc/datadog-agent/datadog.yaml.bak-$(date +%s)
  sudoedit /etc/datadog-agent/datadog.yaml   # near the top of the file: site: <SITE>
  sudo systemctl restart datadog-agent
  ```

  **Verification:** re-run Step 2 (`site:` matches org) and Step 3 (connectivity `PASS`); metrics appear within a few minutes.

### Cause C: Network egress to intake blocked (forwarder dropping transactions)
**Statement:** A firewall, proxy, or DNS failure prevents outbound HTTPS to the Datadog intake, so forwarder workers stay busy and the forwarder drops transactions.
**Chain:**
- root: outbound 443 to the Datadog intake is blocked or unreachable
- s1: forwarder workers block waiting on connections and the retry queue fills
- s2: forwarder logs `the forwarder dropped transactions` and DroppedOnInput rises
- D: no metrics reach Datadog
**Indicators:**
- root: [Step 3] connectivity test prints a `FAIL` / connection-refused / timeout for the intake endpoint
- s1: [Step 1] Forwarder `RetryQueueSize` greater than 0 and `Retried` climbing
- s2: [Step 1] status/log contains `the forwarder dropped transactions`
- D: [Symptom] host shown grey in Infrastructure List
**Interventions:**
- **remediation** (root): the intake must become reachable on 443, directly or through a proxy. Opening a firewall or egress rule is decided and made by the owner of the network or security policy. This runbook gives no command that opens a firewall or egress rule. The Agent's owner tests the path (below) and, where a proxy for this traffic exists, sets `proxy.https` in `datadog.yaml` and restarts; the restart discards the payloads waiting in the in-memory retry queue.

  ```bash
  SITE=<SITE>   # site: of Step 2; datadoghq.com when none is set
  curl -sS -o /dev/null -w '%{http_code}\n' "https://api.${SITE}/api/v1/validate" -H "DD-API-KEY: ${DD_API_KEY}"
  # 200 or 403: the intake answered (403: Cause A or B). Timeout, DNS or TLS error: the path is blocked.
  # Set the key beforehand with `read -rs DD_API_KEY`; no -v, it prints the key header.
  # If a proxy is required, set proxy.https in datadog.yaml, then (collection stops for some seconds):
  sudo systemctl restart datadog-agent
  ```

  **Verification:** re-run Step 3 (connectivity `PASS`) and Step 1 (`Dropped`/`RetryQueueSize` return to 0).
- **mitigation** (s1): raise the in-memory retry queue (default 15728640 bytes) to buffer more while the network is fixed. Where the key is already set the `sed` changes nothing: stop, the restart would only lose data.

  ```bash
  sudo grep -n 'forwarder_retry_queue_payloads_max_size:' /etc/datadog-agent/datadog.yaml   # commented = default; already set = stop here
  sudo sed -i 's/^# *forwarder_retry_queue_payloads_max_size:.*/forwarder_retry_queue_payloads_max_size: 50000000/' /etc/datadog-agent/datadog.yaml
  sudo systemctl restart datadog-agent
  ```

  **Risk:** the restart discards the payloads now in the in-memory retry queue, so the step costs data before it saves any; higher Agent memory use; buffered points are still lost if egress is not restored before the queue overflows. **Duration:** until egress is restored. **Verification:** Step 1 shows `Dropped` and `DroppedOnInput` no longer rising while `RetryQueueSize` drains.

### Cause D: Integration check failing or misconfigured
**Statement:** A specific integration's instance config is wrong (bad endpoint, missing credential, unreachable target), so that check errors and emits no metrics even though the Agent and forwarder are healthy.
**Chain:**
- root: the integration instance config is invalid or its target is unreachable
- s1: the check raises an exception and is marked `[ERROR]`
- s2: the check emits 0 metric samples for that integration
- D: that integration's metrics never appear in Datadog
**Indicators:**
- root: [Step 4] `datadog-agent check <CHECK_NAME>` prints a Python traceback or `[ERROR]`
- s1: [Step 1] status `Running Checks` shows the check with `Errors: 1` / a warning
- s2: [Step 4] check output reports `Metrics: 0` / no series collected
- D: [Symptom] integration's metrics missing while system metrics still report
**Interventions:**
- **remediation** (root): fix the instance YAML under `conf.d/<CHECK_NAME>.d/conf.yaml` (endpoint, credentials, port), then restart.

  ```bash
  sudoedit /etc/datadog-agent/conf.d/<CHECK_NAME>.d/conf.yaml
  sudo systemctl restart datadog-agent   # collection stops for some seconds; payloads in the in-memory retry queue are lost
  ```

  **Verification:** re-run Step 4; instance shows `[OK]` with `Metrics` greater than 0 and the metrics appear in Metrics Explorer.

### Cause E: Tagging gap — host/container tags not applied
**Statement:** Required tags are not configured (`tags`/`DD_TAGS` unset, or a label-to-tag mapping such as `DD_CONTAINER_LABELS_AS_TAGS` or `DD_KUBERNETES_POD_LABELS_AS_TAGS` not defined), so metrics arrive untagged and tag-scoped dashboards and monitors read empty.
**Chain:**
- root: host or container tag configuration is missing/incomplete
- s1: the Agent tagger resolves an empty or partial tag set for the host/container
- s2: metrics are emitted without `env`/`service`/custom tags
- D: tag-scoped dashboards and monitors show no data
**Indicators:**
- root: [Step 5] `datadog.yaml` has no `tags:` and no `*_labels_as_tags:` line, and `DD_TAGS` / `DD_*_LABELS_AS_TAGS` are not in the Agent's environment
- s1: [Step 5] `tagger-list` or the host's tags under `Hostnames` shows an empty or short tag set for the entity
- D: [Symptom] monitors/dashboards filtered by `env`/`service` return no series
**Interventions:**
- **remediation** (root): define host tags and, for containers, the label-to-tag mapping, then restart. Host tags go on everything this Agent sends, so set there only what is true of the whole host; `service` comes from the workload's own labels.

  ```bash
  # Host install: a variable exported in your shell does not reach the Agent service. Set the tags in the file:
  sudo cp -p /etc/datadog-agent/datadog.yaml /etc/datadog-agent/datadog.yaml.bak-$(date +%s)
  sudoedit /etc/datadog-agent/datadog.yaml   # extend an existing block, do not add a second one
  #   tags:
  #     - "env:<ENV>"
  #     - "team:<TEAM>"
  #   container_labels_as_tags:
  #     <LABEL_NAME>: <TAG_KEY>
  sudo systemctl restart datadog-agent   # collection stops for some seconds; payloads in the in-memory retry queue are lost
  # Containerized Agent: set these in the Agent container's environment (docker run -e, Helm values, DaemonSet env) and redeploy it:
  #   DD_TAGS="env:<ENV> team:<TEAM>"                               (whitespace-separated)
  #   DD_CONTAINER_LABELS_AS_TAGS='{"<LABEL_NAME>":"<TAG_KEY>"}'    (container labels)
  #   DD_KUBERNETES_POD_LABELS_AS_TAGS='{"<POD_LABEL>":"<TAG_KEY>"}' (pod labels)
  ```

  **Verification:** re-run Step 5; `tagger-list` and the host's tags under `Hostnames` now list the expected tags and tag-scoped dashboards populate.

### Cause Z: Unidentified
**Statement:** The Agent is running and reachable, but the cause of missing metrics is not isolated by Steps 1–5.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): capture a full diagnostic flare and escalate to the SME / Datadog support.

  ```bash
  umask 077; mkdir -p ~/dd-capture   # the output holds hostnames and endpoints
  sudo datadog-agent status > ~/dd-capture/dd-status.txt
  sudo datadog-agent diagnose >> ~/dd-capture/dd-status.txt
  sudo datadog-agent flare <CASE_ID>   # asks before it uploads
  ```

  **Risk:** the flare uploads the Agent's configuration files and logs to Datadog support after a confirmation prompt. It removes sensitive information such as passwords, API keys, proxy credentials and SNMP community strings; hostnames and the rest of the configuration are sent, so the host's owner agrees first. **Duration:** until SME review. **Verification:** flare archive uploaded and SME engaged with the status/diagnose snapshot.

## Prevention

- Provision the Agent via config management with `api_key` and `site` templated from a validated secret store; never rely on the default site for non-US orgs.
- Add a synthetic/heartbeat monitor on `datadog.agent.up` or metric staleness per host so a silent Agent pages within minutes instead of going unnoticed.
- Bake Unified Service Tagging (`DD_ENV`, `DD_SERVICE`, `DD_VERSION`) plus `DD_TAGS` into the base image / Helm values so tags are never optional.
- Have the network's owner keep outbound 443 to the configured site's intake allowed, and test that path from the deployment network in CI.
- Watch the Forwarder counters of Step 1 from the host's own tooling (an Agent that cannot send cannot report them): rising `Dropped` shows a key or site regression, rising `Errors` a network one.

## Sources

- [Agent Troubleshooting](https://docs.datadoghq.com/agent/troubleshooting/) — top-level no-metrics flow: confirm API key matches the platform, check Metrics Explorer, status command per environment.
- [Agent Status Page](https://docs.datadoghq.com/agent/configuration/agent-status-page/) — exact Forwarder Transactions fields (`Success`, `Errors`, `Dropped`, `DroppedOnInput`, `Retried`, `RetryQueueSize`) and API Keys validity section.
- [Agent Site Issues](https://docs.datadoghq.com/agent/troubleshooting/site/) — verifying `site`/`DD_SITE` matches the org; default `datadoghq.com`.
- [Network Traffic](https://docs.datadoghq.com/agent/configuration/network/) — "the forwarder dropped transactions" cause (busy workers / network), `forwarder_num_workers`, `forwarder_timeout`, `forwarder_retry_queue_payloads_max_size`.
- [Agent Commands](https://docs.datadoghq.com/agent/configuration/agent-commands/) — `status`, `configcheck`, `config`, `diagnose`, `flare` sub-command syntax and platform variants.
- [Troubleshoot an Agent Check](https://docs.datadoghq.com/agent/troubleshooting/agent_check_status/) — `datadog-agent check <CHECK_NAME>`, `--check-rate`, interpreting `[OK]`/`[ERROR]` and metric output.
- [Getting Integrations Working](https://docs.datadoghq.com/agent/troubleshooting/integrations/) — integration under Running Checks but metrics not visible; confirm no errors/warnings.
- [Agent Flare](https://docs.datadoghq.com/agent/troubleshooting/send_a_flare/) — `datadog-agent flare <CASE_ID>` gathers configuration files and logs, removes the listed credentials, and asks before it uploads.
- [Assigning Tags](https://docs.datadoghq.com/getting_started/tagging/assigning_tags/) — `DD_TAGS` whitespace-separated host tags.
- [Docker Tag Extraction](https://docs.datadoghq.com/containers/docker/tag/) — `DD_CONTAINER_LABELS_AS_TAGS` (replaces `DD_DOCKER_LABELS_AS_TAGS`) label-to-tag mapping.
