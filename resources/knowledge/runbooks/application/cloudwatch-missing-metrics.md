---
id: "cloudwatch-missing-metrics"
title: "CloudWatch missing metrics/logs: agent, IAM, namespace, retention, or INSUFFICIENT_DATA"
domain: application
service: aws-cloudwatch
symptom_class: [service_unavailable, data_loss]
severity: high
scope: global
version: "1.0.1"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [cwagent, insufficient-data, access-denied, namespace-mismatch, log-retention, putmetricdata]
difficulty: intermediate
---

## Symptom Recognition

- Expected custom metrics absent from the CloudWatch console; `aws cloudwatch list-metrics --namespace CWAgent` returns an empty `Metrics` array.
- A CloudWatch alarm sits in `INSUFFICIENT_DATA` (`StateValue`) instead of `OK`/`ALARM`.
- No new log events arriving: a log stream's `lastIngestionTime` is stale or the log group/stream does not exist.
- Agent log shows `AccessDenied` / `AccessDeniedException` on `cloudwatch:PutMetricData`, `logs:CreateLogStream`, or `logs:PutLogEvents`.
- `amazon-cloudwatch-agent-ctl -a status` reports `"status": "stopped"` or the service is not running.
- Metrics appear under the default `CWAgent` namespace (or a custom one) but a dashboard/alarm is querying a different namespace or dimension set.

## Applicability

- Amazon CloudWatch agent (unified agent) installed as a package on a Linux host, on EC2 or on premises; AWS CLI v2. Checked against the agent's control script as of 2027-01-01 (multiple configuration files in `amazon-cloudwatch-agent.d/`). On Windows Server the script is `amazon-cloudwatch-agent-ctl.ps1` and the files are under `$Env:ProgramData\Amazon\AmazonCloudWatchAgent\`; in a container (ECS/EKS) Steps 1 and 2 and Cause A's command do not apply. Steps 3, 4 and 6 and Causes C, D and E apply to any publisher.
- Required access: IAM principal able to read CloudWatch/Logs (`cloudwatch:ListMetrics`, `cloudwatch:GetMetricData`, `logs:Describe*`); on the host, the instance role/credentials the agent uses for ingestion.
- Tools: `amazon-cloudwatch-agent-ctl`, AWS CLI (`aws cloudwatch`, `aws logs`, `aws sts`), shell access to the host running the agent.
- Linux config dir: `/opt/aws/amazon-cloudwatch-agent/etc/`; agent log: `/opt/aws/amazon-cloudwatch-agent/logs/amazon-cloudwatch-agent.log`.

## Diagnostic Steps

### Step 1: Check the agent status and effective config

```bash
sudo /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl -a status
sudo ls -l /opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.d/
sudo sh -c 'cat /opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.d/*'
```

Expected output: a JSON status block with `"status": "running"` and a `version`. The active configuration is the set of files in `amazon-cloudwatch-agent.d/`, all of them together: `file_<name>` was applied from a local file, `ssm_<name>` from Parameter Store, `default` is the built-in one. (`etc/amazon-cloudwatch-agent.json` is removed whenever `fetch-config` succeeds, so it is normally absent.) The dump shows the `metrics` section (note the `namespace`, default `CWAgent`) and the `logs.logs_collected.files.collect_list` entries (`log_group_name`, `log_stream_name`).

### Step 2: Inspect the agent log for ingestion errors

```bash
sudo tail -n 100 /opt/aws/amazon-cloudwatch-agent/logs/amazon-cloudwatch-agent.log
sudo grep -iE 'AccessDenied|Throttl|error|no credentials' /opt/aws/amazon-cloudwatch-agent/logs/amazon-cloudwatch-agent.log
```

Expected output: a healthy agent writes no line for a successful publish, so a quiet log is normal. Failures surface as `AccessDenied`/`AccessDeniedException` on `PutMetricData`/`CreateLogStream`/`PutLogEvents` (Cause B); as a credentials error (`NoCredentialProviders` on older agents; the wording depends on the agent's version) or a throttling error; or as `dial tcp <endpoint>:443: i/o timeout` / `RequestError: send request failed` when the agent cannot reach the service endpoint, a network fault that none of the Causes below covers (Cause Z).

### Step 3: Verify the metric is actually present in CloudWatch

```bash
aws cloudwatch list-metrics --namespace CWAgent
aws cloudwatch list-metrics --namespace CWAgent --metric-name mem_used_percent
```

Expected output: a `Metrics` array listing `MetricName`, `Namespace`, and `Dimensions` (e.g. `InstanceId`, `host`). An empty array means that no metric of that namespace is listed in this account and Region; it does not prove that nothing was published. A new metric can take up to 15 minutes to be listed, a metric that has reported no data in the past two weeks is not listed, and the agent may publish to another Region (`agent.region` in its configuration) or namespace (`metrics.namespace`). Run the call in the agent's Region (`--region`).

### Step 4: Verify log group, stream, and last ingestion

```bash
aws logs describe-log-groups --log-group-name-prefix /my/app
aws logs describe-log-streams --log-group-name /my/app/messages \
  --order-by LastEventTime --descending --max-items 1
```

Expected output: `describe-log-groups` shows the group with its `retentionInDays` (absent when events never expire; with a `retentionPolicyName` when an account-level policy sets it). `describe-log-streams` shows the newest stream with its `lastIngestionTime` (epoch ms). That value, and the last-event time the streams are ordered by, are updated with a delay, typically under an hour: a value up to about an hour old does not show that ingestion has stopped. A missing group/stream, or a `lastIngestionTime` many hours or days in the past, signals ingestion has stopped.

### Step 5: Confirm the credentials/role the agent uses

```bash
aws sts get-caller-identity
aws iam list-attached-role-policies --role-name <instance-role-name>
```

Expected output: `get-caller-identity` returns the `Arn` of the identity the AWS CLI uses in this shell. That is the agent's identity only if both end at the instance profile: the agent looks first at the credentials file named in its `common-config.toml`, then at `.aws/credentials` in the home directory of the user it runs as (root, or `run_as_user`), and at the instance profile last, and as a systemd service it does not see the shell's `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`. `list-attached-role-policies` (it needs `iam:ListAttachedRolePolicies`; a refusal here is the operator's, not the agent's) lists managed policies only. It should list `CloudWatchAgentServerPolicy` (which grants `cloudwatch:PutMetricData`, `logs:CreateLogGroup`, `logs:CreateLogStream`, `logs:PutLogEvents`, `logs:DescribeLogStreams`, `logs:DescribeLogGroups`), unless the role gets those actions from another managed policy or from an inline one (`aws iam list-role-policies --role-name <instance-role-name>`).

### Step 6: Inspect the alarm definition for missing-data handling

```bash
aws cloudwatch describe-alarms --alarm-names <alarm-name> \
  --query 'MetricAlarms[0].{Namespace:Namespace,MetricName:MetricName,Dimensions:Dimensions,Period:Period,TreatMissingData:TreatMissingData,State:StateValue}'
```

Expected output: the alarm's `Namespace`/`MetricName`/`Dimensions`/`Period`, its `TreatMissingData` (`missing`|`breaching`|`notBreaching`|`ignore`; `missing` is the default), and `StateValue`. Compare these exactly against what Step 3 reported as published: the namespace, the metric name and every dimension name and value must be the same. `null` for the whole result means that no metric alarm has that name in this Region (composite alarms are not returned by this call); `null` for `Namespace` and `MetricName` alone means a metric-math alarm, whose metrics are under `Metrics`: print it without `--query`.

## Causes

### Cause A: CloudWatch agent is not running (stopped, crashed, or never started)

**Statement:** The CloudWatch agent process is stopped, crashed on a bad config, or was never started, so no metrics or log events are published to CloudWatch at all.
**Chain:**
- root: the `amazon-cloudwatch-agent` service is not running (stopped/crashed/never started)
- s1: no `PutMetricData` / `PutLogEvents` calls are made from the host
- D: expected metrics and log streams are absent in CloudWatch
**Indicators:**
- root: [Step 1] `amazon-cloudwatch-agent-ctl -a status` reports `"status": "stopped"`
- s1: [Step 2] the agent log has no recent lines or ends with a startup error; a configuration that failed validation is reported in `/opt/aws/amazon-cloudwatch-agent/logs/configuration-validation.log`
- D: [Step 3] `list-metrics` returns an empty `Metrics` array for the namespace
**Interventions:**
- **remediation** (root): apply the (corrected) configuration and start the agent with it. `fetch-config` replaces the whole active configuration set: a file in `etc/amazon-cloudwatch-agent.d/` that this call does not name (one added with `append-config`, or one from Parameter Store) is no longer collected. List that directory first (Step 1) and add the others again with `-a append-config`. `-s` stops and starts the agent.

  ```bash
  # -c: your own source file, kept outside amazon-cloudwatch-agent.d/ (or ssm:<parameter-name>)
  # -m: ec2 on an EC2 instance, onPremise on any other host
  sudo /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl \
    -a fetch-config -m ec2 -s \
    -c file:<path-to-your-source-config.json>
  ```

  Do not pass `etc/amazon-cloudwatch-agent.json`: `fetch-config` deletes that file once it has applied a configuration, so on a host configured this way it is absent and the command ends before the agent is started. If the source file is lost, copy the fragment out of `amazon-cloudwatch-agent.d/` to another path first. A configuration that fails validation is reported in `/opt/aws/amazon-cloudwatch-agent/logs/configuration-validation.log`.

  **Verification:** re-run Step 1 and confirm `"status": "running"`; Step 3 then lists the expected metrics (a metric that is new, or was silent for more than two weeks, can take up to 15 minutes to be listed).

### Cause B: IAM role/credentials lack CloudWatch publish permissions

**Statement:** The IAM role or credentials the agent uses do not grant the publish permissions (`cloudwatch:PutMetricData`, `logs:CreateLogStream`/`CreateLogGroup`/`PutLogEvents`), so every ingestion call is rejected with AccessDenied even though the agent is running.
**Chain:**
- root: the instance role/credentials are missing `CloudWatchAgentServerPolicy` (or equivalent publish permissions)
- s1: each `PutMetricData` / `PutLogEvents` call is rejected with `AccessDenied`
- D: metrics and log events never reach CloudWatch
**Indicators:**
- root: [Step 5] `list-attached-role-policies` output does not include `CloudWatchAgentServerPolicy`, and no other managed or inline policy of the role grants the publish actions
- s1: [Step 2] agent log contains `AccessDenied` / `AccessDeniedException` on `PutMetricData` or `CreateLogStream`
- D: [Step 3] published namespace stays empty in `list-metrics`
**Interventions:**
- **remediation** (root): the fix is a grant: the role the agent uses must be allowed to publish. Attaching a policy to a role is a change of who may do what, and the role's owner decides it. This runbook gives no command that attaches or writes a policy. Hand the owner:
  - the `AccessDenied` lines from the agent log (Step 2), which name the refused action;
  - the role's policies, managed and inline:

  ```bash
  aws iam list-attached-role-policies --role-name <instance-role-name>
  aws iam list-role-policies --role-name <instance-role-name>
  ```

  The change, in words: attach AWS's managed policy `CloudWatchAgentServerPolicy` to that role, or add the missing publish actions to the role's own policy. **Risk:** the managed policy is wider than publishing. On all resources it also allows `logs:PutRetentionPolicy` (which can shorten a log group's retention), `ec2:DescribeTags`, `ec2:DescribeVolumes` and the X-Ray write actions, and it allows `ssm:GetParameter` on parameters named `AmazonCloudWatch-*`; everything that can use the role gets these. Undo: the owner detaches the policy.

  **Verification:** after the owner's change, re-run Step 5, then check Step 2 for no new `AccessDenied` lines and Step 3 for the metrics (a new metric can take up to 15 minutes to be listed).

### Cause C: Namespace or dimension mismatch between publisher and consumer

**Statement:** The agent publishes metrics correctly but under a different `namespace` or dimension set (e.g. custom namespace, or `append_dimensions` differences) than the dashboard/alarm queries, so the data exists but the query finds nothing.
**Chain:**
- root: the publishing config's `namespace`/dimensions differ from what the alarm or query references (default is `CWAgent`)
- s1: the metric exists under the published namespace/dimensions but not under the queried ones
- D: the dashboard/alarm shows no data and the alarm reads INSUFFICIENT_DATA
**Indicators:**
- root: [Step 1] the config `metrics.namespace` (or `append_dimensions`) differs from the alarm's `Namespace`/`Dimensions` in Step 6
- s1: [Step 3] `list-metrics` returns the metric under the *published* namespace but with different dimensions than queried
- D: [Step 6] alarm `Namespace`/`Dimensions` do not match the published values; `State` is `INSUFFICIENT_DATA`
**Interventions:**
- **remediation** (root): point the alarm/query at the exact namespace and dimensions the agent publishes. `put-metric-alarm` does not edit an alarm: it overwrites the whole configuration of the alarm of that name, so every option that is not repeated (its actions above all) is lost. Print the alarm first, then repeat every value it has and change only `--namespace`/`--dimensions`. The alarm's owner decides.

  ```bash
  # 1. The alarm as it is now; keep the file, it is the only way back
  aws cloudwatch describe-alarms --alarm-names <alarm-name> \
    --query 'MetricAlarms[0]' | tee alarm-before.json
  # 2. The same alarm on the published namespace and dimensions (Step 3's values,
  #    one Name=,Value= pair per published dimension); every other value copied
  #    from alarm-before.json
  aws cloudwatch put-metric-alarm --alarm-name <alarm-name> \
    --namespace <published-namespace> --metric-name <MetricName> \
    --dimensions Name=<name>,Value=<value> \
    --statistic <Statistic> --period <Period> --evaluation-periods <EvaluationPeriods> \
    --threshold <Threshold> --comparison-operator <ComparisonOperator> \
    --treat-missing-data <TreatMissingData> \
    --alarm-actions <AlarmActions> --ok-actions <OKActions> \
    --insufficient-data-actions <InsufficientDataActions>
  ```

  Leave an option out only if `alarm-before.json` has no value for it; add `--no-actions-enabled` if its `ActionsEnabled` is false (left out, the alarm's actions are switched on), and `--datapoints-to-alarm`, `--unit`, `--alarm-description`, `--extended-statistic`, `--evaluate-low-sample-count-percentile` where it has them. Not for an alarm with a `Metrics` list (metric math). **Risk:** a value left out or mistyped silently changes what the alarm watches and whom it notifies; undo by putting the old values back the same way.

  **Verification:** Step 6 shows Step 3's published `Namespace`/`Dimensions` and the alarm leaves `INSUFFICIENT_DATA`.

### Cause D: Log events expired by an aggressive log-group retention setting

**Statement:** The log group's `retentionInDays` is set so low that recently ingested events are already marked for deletion, so log events that were ingested no longer appear when queried.
**Chain:**
- root: the log group's `retentionInDays` is shorter than the window being queried
- s1: events older than the retention window are marked for deletion and removed
- D: expected log events are absent even though the stream exists and ingested them
**Indicators:**
- root: [Step 4] `describe-log-groups` shows a small `retentionInDays` (e.g. 1) on the group
- s1: [Step 4] the stream's `lastIngestionTime` is recent but events beyond the window are gone
- D: [Step 4] queries over the expired window return no events for an existing stream
**Interventions:**
- **remediation** (root): raise retention to cover the needed window. Read the current value first and set only a larger one: a value below the current retention deletes the older events of every stream in the group, for good. Allowed values: 1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653. The log group's owner decides (longer retention is billed as storage).

  ```bash
  # 1. Current retention, and whether an account-level policy sets it
  aws logs describe-log-groups --log-group-name-prefix /my/app/messages \
    --query 'logGroups[].[logGroupName,retentionInDays,retentionPolicyName]'
  # 2. Only with <days> larger than the retentionInDays shown
  #    (no retentionInDays = events never expire: this Cause does not apply, do not run)
  aws logs put-retention-policy \
    --log-group-name /my/app/messages --retention-in-days <days>
  ```

  If `retentionPolicyName` is shown, an account-level retention policy decides: the call succeeds but changes nothing while that policy applies. Raising retention brings back nothing that is already deleted; events past the old limit that are not yet deleted (deletion typically follows within 72 hours) are kept under the new one.

  **Verification:** re-run Step 4 and confirm `retentionInDays` is the new value; events ingested from now on are retained for the full window.
- **mitigation** (s1): for events still within the (short) window, query and export them before they expire. Set `HOURS` to how far back the export must reach (the example takes 24 hours; the retention window is the most that is still there).

  ```bash
  HOURS=24
  aws logs filter-log-events --log-group-name /my/app/messages \
    --start-time $(( ($(date +%s) - HOURS * 3600) * 1000 )) > export.json
  ```

  **Risk:** only captures events still present; nothing recovers events already deleted. **Duration:** one-off, run before the retention boundary passes. **Verification:** `export.json` contains the events of interest.

### Cause E: Alarm in INSUFFICIENT_DATA because the metric reports sparsely

**Statement:** The resource emits the metric only when active (e.g. Lambda's provisioned-concurrency metrics, or those of an EBS volume that is not attached), so during inactivity there are no data points and the alarm goes INSUFFICIENT_DATA while waiting for data.
**Chain:**
- root: the source publishes the metric only when active; in an idle stretch every data point of the evaluation range is missing
- s1: CloudWatch applies the `TreatMissingData` rule
- D: the alarm sits in `INSUFFICIENT_DATA` despite a healthy resource
**Indicators:**
- root: [Step 3] `list-metrics` confirms the metric exists but `get-metric-statistics` (same dimensions) returns gaps during idle windows and data again when the resource is active. A stopped publisher (Causes A, B) looks the same for two weeks: for an agent metric rule it out with Steps 1 and 2 first
- s1: [Step 6] alarm `TreatMissingData` is `missing` and `State` is `INSUFFICIENT_DATA` (true under Causes A to C too: root decides)
- D: [Symptom] alarm `StateValue` is `INSUFFICIENT_DATA` while the resource is confirmed healthy
**Interventions:**
- **defensive_fix** (s1): set `treat-missing-data` deliberately — `notBreaching` for "idle is fine", or `ignore` to keep the state the alarm had (`missing`, the default, is what gives `INSUFFICIENT_DATA`). `notBreaching` also shows `OK` when the publisher has stopped for good (Causes A, B): use it only for a metric that is sparse by design. `put-metric-alarm` overwrites the whole alarm of that name: print the alarm first, repeat every value it has and change only `--treat-missing-data`. The alarm's owner decides.

  ```bash
  # 1. The alarm as it is now; keep the file, it is the only way back
  aws cloudwatch describe-alarms --alarm-names <alarm-name> \
    --query 'MetricAlarms[0]' | tee alarm-before.json
  # 2. The same alarm, other values copied from alarm-before.json
  aws cloudwatch put-metric-alarm --alarm-name <alarm-name> \
    --namespace <Namespace> --metric-name <MetricName> \
    --dimensions Name=<name>,Value=<value> \
    --statistic <Statistic> --period <Period> --evaluation-periods <EvaluationPeriods> \
    --threshold <Threshold> --comparison-operator <ComparisonOperator> \
    --alarm-actions <AlarmActions> --ok-actions <OKActions> \
    --insufficient-data-actions <InsufficientDataActions> \
    --treat-missing-data notBreaching
  ```

  Leave an option out only if `alarm-before.json` has no value for it; add `--no-actions-enabled` if its `ActionsEnabled` is false (left out, the alarm's actions are switched on), and `--datapoints-to-alarm`, `--unit`, `--alarm-description`, `--extended-statistic`, `--evaluate-low-sample-count-percentile` where it has them. Not for an alarm with a `Metrics` list. Undo: put the old values back the same way.

  **Verification:** Step 6 shows the chosen `TreatMissingData`; with `notBreaching` the alarm leaves `INSUFFICIENT_DATA` in idle windows.

### Cause Z: Unidentified

**Statement:** Missing metrics or logs are confirmed but none of the known roots above is established by the diagnostics gathered.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the CloudWatch/observability SME on call.

  ```bash
  sudo /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl -a status > cw-snap-status.json
  sudo tail -n 500 /opt/aws/amazon-cloudwatch-agent/logs/amazon-cloudwatch-agent.log > cw-snap-agent.log
  aws sts get-caller-identity > cw-snap-identity.json
  aws cloudwatch list-metrics --namespace CWAgent > cw-snap-metrics.json
  aws logs describe-log-groups > cw-snap-loggroups.json
  ```

  **Risk:** read-only; no impact to the running agent. **Duration:** one-off during the incident window. **Verification:** confirm all five snapshot files are written, then hand off for analysis.

## Prevention

- Alarm on the agent's own heartbeat: publish/scrape a liveness metric and alert when `amazon-cloudwatch-agent` stops, so a silent agent is caught before data gaps accrue.
- Attach `CloudWatchAgentServerPolicy` via the instance role in your launch template / ASG / IaC so new hosts can never start without publish permissions; it is a grant, which the role's owner decides (Cause B).
- Standardize the metric `namespace` and `append_dimensions` in a shared agent config so dashboards and alarms always reference the same namespace/dimensions.
- Set log-group `retentionInDays` explicitly (and consistently) in IaC; never leave a production log group at 1-day retention by accident. A value below the current one deletes the older events for good.
- Choose `TreatMissingData` deliberately for every alarm: `missing` for stop/terminate/reboot/recover actions, `notBreaching` for sparsely reported metrics, and trigger only on the `ALARM` state.
- Periodically reconcile `aws cloudwatch list-metrics` output against expected metrics in a synthetic check to detect publish gaps early.

## Sources

- [Troubleshooting the CloudWatch agent](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/troubleshooting-CloudWatch-Agent.html) — `amazon-cloudwatch-agent-ctl -a status`, the default `CWAgent` namespace, config dir `/opt/aws/amazon-cloudwatch-agent/etc/...`, and the agent log file location/rotation.
- [CloudWatch agent credentials preference](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/CloudWatch-Agent-Credentials-Preference.html) — the order in which the agent looks for credentials (`common-config.toml`, the home directory of the user it runs as, the task role, the instance profile).
- [CloudWatchAgentServerPolicy (AWS managed policy)](https://docs.aws.amazon.com/aws-managed-policy/latest/reference/CloudWatchAgentServerPolicy.html) — exact actions granted (`PutMetricData`, `CreateLogGroup`/`CreateLogStream`/`PutLogEvents`, `DescribeLogStreams`/`DescribeLogGroups`).
- [CloudWatch agent prerequisites — IAM roles and users](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/prerequisites.html) — creating the agent's EC2 role with `CloudWatchAgentServerPolicy` and attaching that role to the instance.
- [Configuring how CloudWatch alarms treat missing data](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/alarms-and-missing-data.html) — `TreatMissingData` values (`breaching`/`notBreaching`/`ignore`/`missing`), INSUFFICIENT_DATA evaluation behavior, metrics that report only intermittently by design, and the recommendation to treat missing data as `missing` for alarms taking stop/terminate/reboot/recover actions.
- [Using Amazon CloudWatch alarms](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/CloudWatch_Alarms.html) — alarm states (`OK`/`ALARM`/`INSUFFICIENT_DATA`), `describe-alarms` for reading an alarm's configuration, and INSUFFICIENT_DATA on a resource that stops sending metric data.
- [Working with log groups and log streams](https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/Working-with-log-groups-and-streams.html) — retention applies to groups, expired events deleted, ~72h delete delay.
- [describe-log-groups (AWS CLI)](https://docs.aws.amazon.com/cli/latest/reference/logs/describe-log-groups.html) — `retentionInDays` valid values.
- [describe-log-streams (AWS CLI)](https://docs.aws.amazon.com/cli/latest/reference/logs/describe-log-streams.html) — `--order-by LastEventTime --descending` and `lastIngestionTime`.
- [put-metric-alarm (AWS CLI)](https://docs.aws.amazon.com/cli/latest/reference/cloudwatch/put-metric-alarm.html) — `--namespace`/`--dimensions`/`--treat-missing-data` alarm syntax.
