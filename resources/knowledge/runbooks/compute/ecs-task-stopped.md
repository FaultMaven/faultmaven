---
id: "ecs-task-stopped"
title: "AWS ECS tasks repeatedly stop and won't stay running"
domain: compute
service: aws-ecs
symptom_class: [crash_loop, service_unavailable]
severity: high
scope: global
version: "1.0.1"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [cannot-pull-container-error, resource-initialization-error, out-of-memory-error, exit-code-137, elb-health-checks, fargate]
difficulty: intermediate
---

## Symptom Recognition

- ECS service event log shows tasks repeatedly transitioning to `STOPPED` and the service never reaches steady state: `service <name> has reached a steady state` never appears; instead repeated `service <name> has started 1 tasks` / `has stopped 1 running tasks`.
- `aws ecs describe-tasks` returns `lastStatus: STOPPED` with a populated `stoppedReason` / `stopCode` and, if a container ran, usually a non-zero `exitCode`.
- Common reason strings (AWS changes the wording; match the error name, not the whole sentence):
  - `CannotPullContainerError: ...` (image cannot be retrieved)
  - `ResourceInitializationError: unable to pull secrets or registry auth: ...`
  - `OutOfMemoryError: Container killed due to memory usage` (shown in the container's `reason`)
  - `Essential container in task exited`
  - `Task failed ELB health checks in (target-group arn:aws:elasticloadbalancing:...)`
- Running task count oscillates near zero; downstream `503 Service Unavailable` from the load balancer because no healthy targets are registered.

## Applicability

- Amazon ECS on EC2 launch type or Fargate launch type (platform versions in current support).
- Required IAM access: `ecs:ListTasks`, `ecs:DescribeTasks`, `ecs:DescribeServices`, `ecs:DescribeTaskDefinition`, `elasticloadbalancing:DescribeTargetHealth`, `elasticloadbalancing:DescribeTargetGroups`, `logs:GetLogEvents`, `cloudwatch:GetMetricStatistics`, and `ecr:GetAuthorizationToken` for the ECR login. The Interventions also need `ecs:RegisterTaskDefinition` (with `iam:PassRole` on the task's roles), `ecs:UpdateService`, `elasticloadbalancing:ModifyTargetGroup` and, for the ECR mirror, `ecr:CreateRepository` and push permissions.
- Tools: AWS CLI v2 (`aws ecs`, `aws elbv2`, `aws logs`), configured credentials/region; `docker` for the ECR mirror in Cause A.
- Environment: set `CLUSTER`, `SERVICE` and `REGION` first; each other `$NAME` in a command (`$TASK_ARN`, `$LOG_GROUP`, `$TARGET_GROUP_ARN`, `$FAMILY`, ...) is a value you read in an earlier step or choose.
- Assumes the task definition's `awslogs` (or `awsfirelens`) log driver is configured so container stdout/stderr is queryable in CloudWatch Logs.

## Diagnostic Steps

### Step 1: List the most recently stopped tasks for the service

```bash
aws ecs list-tasks \
  --cluster "$CLUSTER" \
  --service-name "$SERVICE" \
  --desired-status STOPPED \
  --region "$REGION"
```

Expected output: a `taskArns` array of recently stopped task ARNs. An empty array means no stopped tasks are retained (stopped tasks appear in the results for at least one hour) — re-run shortly after a failure.

### Step 2: Inspect the stopped task's stopCode, stoppedReason, and container exitCode

```bash
aws ecs describe-tasks \
  --cluster "$CLUSTER" \
  --tasks "$TASK_ARN" \
  --region "$REGION" \
  --query 'tasks[0].{stopCode:stopCode,stoppedReason:stoppedReason,containers:containers[].{name:name,exitCode:exitCode,reason:reason}}'
```

Expected output: a JSON object with the task-level `stopCode` and `stoppedReason`, plus each container's `exitCode` and `reason`. This is the primary signal that selects which Cause below applies.

### Step 3: Read the container application logs around the stop time

```bash
aws logs get-log-events \
  --log-group-name "$LOG_GROUP" \
  --log-stream-name "$LOG_STREAM" \
  --region "$REGION" \
  --limit 100
```

Expected output: the container's stdout/stderr. Look for application stack traces, `OutOfMemoryError`, missing-file/`exec` errors, or "permission denied" messages emitted just before exit. (Derive `$LOG_GROUP`/`$LOG_STREAM` from the task definition's `logConfiguration` and the task ID.)

### Step 4: Check service health-check configuration and target health

```bash
aws ecs describe-services \
  --cluster "$CLUSTER" \
  --services "$SERVICE" \
  --region "$REGION" \
  --query 'services[0].{taskDef:taskDefinition,grace:healthCheckGracePeriodSeconds,lb:loadBalancers}'

aws elbv2 describe-target-health \
  --target-group-arn "$TARGET_GROUP_ARN" \
  --region "$REGION" \
  --query 'TargetHealthDescriptions[].{target:Target.Id,state:TargetHealth.State,reason:TargetHealth.Reason,desc:TargetHealth.Description}'
```

Expected output: the task definition revision the service runs now, the configured `healthCheckGracePeriodSeconds` and load balancer block, plus per-target health state/reason (e.g. `unhealthy` / `Target.ResponseCodeMismatch` / `Target.Timeout`, which the load balancer's console page words `Request timed out`).

## Causes

### Cause A: Container image cannot be pulled
**Statement:** ECS cannot retrieve the task's container image because the image reference is wrong or the pull path is broken (missing/incorrect tag, registry-auth/IAM failure, no network route to the registry, or DockerHub rate limit), so no container ever starts.
**Chain:**
- root: image pull request fails at task launch
- s1: container never enters RUNNING; task is stopped before app code executes
- D: task repeatedly stops / service never reaches steady state
**Indicators:**
- root: [Step 2] `stoppedReason` contains `CannotPullContainerError`
- root: [Step 2] for Fargate registry-auth/network failures, `stoppedReason` starts with `ResourceInitializationError` and contains `unable to pull secrets or registry auth` (the unreachable service may be ECR, Secrets Manager or Systems Manager)
- s1: [Step 3] no application log lines exist for the container (log stream absent; one empty `get-log-events` page is not proof)
**Interventions:**
- **remediation** (root): Correct the `image` name/tag in the task definition and confirm the task's subnet has a route to the registry (NAT gateway, or the ECR VPC endpoints plus the S3 gateway endpoint). If `stoppedReason` says `not authorized to perform: ecr:BatchGetImage`, the pulling role (task execution role on Fargate, container instance role on EC2) lacks ECR pull permission, which AWS's managed `AmazonECSTaskExecutionRolePolicy` includes; `pull access denied` without it can also mean the image does not exist. Granting that permission widens what the role may do for every task using it; the role's owner decides. This runbook gives no command that changes an IAM role or policy. Then register the revision and redeploy, which replaces running tasks; undo with `update-service` to the previous `family:revision` (`taskDef` in Step 4).

  ```bash
  aws ecs register-task-definition --cli-input-json file://taskdef.json --region "$REGION"
  aws ecs update-service --cluster "$CLUSTER" --service "$SERVICE" \
    --task-definition "$FAMILY" --force-new-deployment --region "$REGION"
  ```

  **Verification:** Re-run Step 2 on the next launched task; `stoppedReason` no longer contains `CannotPullContainerError` and the task reaches `RUNNING`.
- **defensive_fix** (s1): For DockerHub rate-limit pulls, authenticate the pull or mirror the image into private ECR to remove the anonymous quota, then set `image` to the copy as above. ECR bills the stored images.

  ```bash
  aws ecr create-repository --repository-name "$REPO" --region "$REGION"
  docker pull "$SRC_IMAGE"
  docker tag "$SRC_IMAGE" "$ACCOUNT.dkr.ecr.$REGION.amazonaws.com/$REPO:$TAG"
  aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$ACCOUNT.dkr.ecr.$REGION.amazonaws.com"
  docker push "$ACCOUNT.dkr.ecr.$REGION.amazonaws.com/$REPO:$TAG"
  ```

  **Verification:** New task pulls from ECR; Step 2 shows no `CannotPullContainerError` and Step 3 shows app startup logs.

### Cause B: Container exhausts its memory allocation and is OOM-killed
**Statement:** The container's working-set memory exceeds the memory allocated in the task definition (the task-level or container-level `memory` hard limit; `memoryReservation` is only a soft limit), so the kernel OOM-killer terminates it.
**Chain:**
- root: process memory usage exceeds the task definition's memory limit
- s1: kernel OOM-killer terminates the container process
- s2: essential container exits after SIGKILL; ECS stops the task
- D: task repeatedly stops / service never reaches steady state
**Indicators:**
- root: [Step 2] a container's `reason` (`containers[].reason`, not the task's `stoppedReason`) contains `OutOfMemoryError: Container killed due to memory usage`
- s2: [Step 2] that container's `exitCode` is `137` (SIGKILL); `137` alone is not proof, since ECS also sends SIGKILL to a container that has not exited 30 seconds after a stop, and `139` is SIGSEGV (an application crash, Cause C)
- s1: [Step 3] logs break off abruptly just before exit. A logged `java.lang.OutOfMemoryError` is the JVM's own failure (often its heap limit), not the kernel's kill: without the container `reason` above it points to Cause C
**Interventions:**
- **remediation** (root): Raise the memory allocation to fit observed usage (task-level `memory` and/or container `memory`), register the revision (`taskdef.json` is `register-task-definition` input holding the complete definition, not raw `describe-task-definition` output), and redeploy. The deployment replaces the service's running tasks under its deployment configuration; undo with `update-service` to the previous `family:revision` (`taskDef` in Step 4, noted before the change). On EC2 the larger task must still fit an instance; on Fargate task `memory` must be a value AWS allows for the task `cpu`.

  ```bash
  aws ecs register-task-definition --cli-input-json file://taskdef.json --region "$REGION"
  aws ecs update-service --cluster "$CLUSTER" --service "$SERVICE" \
    --task-definition "$FAMILY" --force-new-deployment --region "$REGION"
  ```

  **Verification:** After redeploy, watch the service's `MemoryUtilization` (memory in use by all the service's tasks divided by the memory they reserve, so one task's spike is diluted) and confirm it stays well below 100%; re-run Step 2 — no `OutOfMemoryError`, task stays `RUNNING`.

  ```bash
  aws cloudwatch get-metric-statistics --namespace AWS/ECS --metric-name MemoryUtilization \
    --dimensions Name=ClusterName,Value="$CLUSTER" Name=ServiceName,Value="$SERVICE" \
    --start-time "$START" --end-time "$END" --period 60 --statistics Maximum --region "$REGION"
  ```

### Cause C: Application/entrypoint error causes the essential container to exit
**Statement:** The essential container's own process fails — a bad `ENTRYPOINT`/`CMD`, a missing binary, a config/permission error, or an application crash — so it exits non-zero and ECS stops the whole task.
**Chain:**
- root: essential container process fails on startup or crashes at runtime
- s1: essential container exits non-zero; ECS stops the task because an essential container exited
- D: task repeatedly stops / service never reaches steady state
**Indicators:**
- s1: [Step 2] `stopCode` is `EssentialContainerExited` (`stoppedReason` usually reads `Essential container in task exited`) and no container `reason` contains `OutOfMemoryError` (that is Cause B)
- root: [Step 2] the container `exitCode` is non-zero; as a rule of thumb `1` is an application error and `139` a segmentation fault; the number is the process's own, so the Step 3 logs decide
- root: [Step 3] logs show the application stack trace, `exec ... no such file or directory`, or `permission denied` immediately before exit
**Interventions:**
- **remediation** (root): Fix the container command/application — correct the `entryPoint`/`command`/`image` so the binary exists and is executable, or fix the application bug surfaced in Step 3 logs. Register the revision (`taskdef.json` is `register-task-definition` input holding the complete definition, not raw `describe-task-definition` output) and redeploy. The deployment replaces the service's running tasks under its deployment configuration; undo with `update-service` to the previous `family:revision` (`taskDef` in Step 4, noted before the change).

  ```bash
  aws ecs register-task-definition --cli-input-json file://taskdef.json --region "$REGION"
  aws ecs update-service --cluster "$CLUSTER" --service "$SERVICE" \
    --task-definition "$FAMILY" --force-new-deployment --region "$REGION"
  ```

  **Verification:** Re-run Step 2 on the new task — container `exitCode` is `0`/absent and `lastStatus` is `RUNNING`; Step 3 shows the app reaching its normal "listening"/ready log line.

### Cause D: Tasks fail load balancer health checks before becoming ready
**Statement:** The task starts but does not pass the target group health check within the service's `healthCheckGracePeriodSeconds` — because the app is still bootstrapping, or the health check port/path is misconfigured — so ECS deregisters and stops the task and starts a new one in a loop.
**Chain:**
- root: task cannot pass the ELB health check within the configured grace period (slow startup or wrong port/path)
- s1: target group marks the task `unhealthy`
- s2: ECS scheduler deregisters and stops the task, then launches a replacement
- D: task repeatedly stops / service never reaches steady state
**Indicators:**
- s2: [Step 2] `stoppedReason` contains `Task failed ELB health checks in (target-group`
- s1: [Step 4] `describe-target-health` shows the target `state` `unhealthy` with reason such as `Target.ResponseCodeMismatch` or `Target.Timeout` (a timeout on the right port can also be a security group that does not admit the load balancer: a matter for its owner, no command here)
- root: [Step 4] `healthCheckGracePeriodSeconds` is shorter than the app's observed cold-start time (e.g. grace period `0`/unset while app needs tens of seconds)
**Interventions:**
- **remediation** (root): Correct the target group health check `port`/`path`/expected matcher to hit a real ready endpoint the container serves (addresses the wrong-port/path branch of the root). First record the current values with `aws elbv2 describe-target-groups --target-group-arns "$TARGET_GROUP_ARN"`; undo by setting them again. The change applies to every target in the group. `$HEALTH_PATH`, `$HEALTH_PORT` (a number, or `traffic-port`) and `$HTTP_CODES` are what the application really serves (path, codes: HTTP/HTTPS only); a matcher narrower than the current one can turn healthy targets unhealthy.

  ```bash
  aws elbv2 modify-target-group --target-group-arn "$TARGET_GROUP_ARN" \
    --health-check-path "$HEALTH_PATH" --health-check-port "$HEALTH_PORT" \
    --matcher HttpCode="$HTTP_CODES" --region "$REGION"
  ```

  **Verification:** Re-run Step 4 — targets transition to `healthy`; service event log shows it reached a steady state.
- **defensive_fix** (s1): Increase the service health check grace period so the scheduler ignores health checks while the app cold-starts (addresses the slow-startup branch). Set `$GRACE_SECONDS` above both the measured cold-start time and the current value from Step 4: a fixed number can lower a longer grace period already set. A broken task is then kept that much longer. Undo by setting the earlier value again; this starts no new deployment.

  ```bash
  aws ecs update-service --cluster "$CLUSTER" --service "$SERVICE" \
    --health-check-grace-period-seconds "$GRACE_SECONDS" --region "$REGION"
  ```

  **Verification:** Re-run Step 4 — `healthCheckGracePeriodSeconds` reflects the new value and targets reach `healthy`; Step 1 stops returning fresh stopped tasks.

### Cause Z: Unidentified
**Statement:** None of the known stop signatures above match — the `stoppedReason`/`exitCode` and logs do not correspond to a recognized image-pull, OOM, application-exit, or health-check failure.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): Capture a full diagnostic snapshot of the stopped task, service state, and logs, then escalate to the ECS SME with the artifacts attached.

  ```bash
  aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$TASK_ARN" --region "$REGION" > task.json
  aws ecs describe-services --cluster "$CLUSTER" --services "$SERVICE" --region "$REGION" > service.json
  aws ecs describe-task-definition --task-definition "$FAMILY" --region "$REGION" > taskdef-snapshot.json
  aws logs get-log-events --log-group-name "$LOG_GROUP" --log-stream-name "$LOG_STREAM" --region "$REGION" > container.log
  ```

  **Risk:** Diagnostic-only; collecting logs/describe output makes no change to the running service; the task definition and logs can hold plaintext secrets, so remove them before sharing. **Duration:** Indefinite — escalate promptly so the crash loop is investigated. **Verification:** `task.json`, `service.json`, `taskdef-snapshot.json`, and `container.log` are non-empty and attached to the escalation.

## Prevention

- Pin images by immutable digest or controlled tag, mirror third-party images into private ECR, and validate the `executionRoleArn` (ECR pull + CloudWatch Logs) and registry network path (NAT gateway, or ECR VPC endpoints plus the S3 gateway endpoint) before deploys.
- Size task memory from observed `MemoryUtilization`; alarm on `AWS/ECS` `MemoryUtilization` (e.g. ≥ 85%; it is the service-wide figure, so one leaking task can be killed below it).
- Validate `entryPoint`/`command` and run the image locally before registering; gate deploys on a smoke test of the container's start path.
- Set `healthCheckGracePeriodSeconds` to comfortably exceed measured cold-start time, and point the target group health check at a lightweight readiness endpoint with the correct port/path/matcher.
- Add a CloudWatch alarm on a low `RunningTaskCount` (a Container Insights metric in the `ECS/ContainerInsights` namespace, so Container Insights must be on), and subscribe to ECS Task State Change events (EventBridge → SNS) to alert on repeated `STOPPED` transitions.

## Sources

- [Ecs task stopped](https://repost.aws/knowledge-center/ecs-task-stopped) — top-level stopped-task troubleshooting workflow: `aws ecs list-tasks --desired-status STOPPED`, `aws ecs describe-tasks`, `stopCode`/`stoppedReason`/`reason` fields, exit codes (0/1/137) and their meanings.
- [Stopped task error codes](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/stopped-task-error-codes.html) — the stopped-task error categories (`CannotPullContainer`, `ResourceInitializationError`, `OutOfMemoryError` and others), each linking to its own page.
- [Stopped task error message updates](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/stopped-tasks-error-messages-updates.html) — current and earlier wording of the pull and registry-auth messages.
- [Describe tasks](https://docs.aws.amazon.com/cli/latest/reference/ecs/describe-tasks.html) — `stopCode` values, container `reason` and `exitCode`, how long stopped tasks are returned.
- [ECR VPC endpoints](https://docs.aws.amazon.com/AmazonECR/latest/userguide/vpc-endpoints.html) — the S3 gateway endpoint is needed beside the ECR endpoints.
- [ECS agent source](https://github.com/aws/amazon-ecs-agent/blob/master/agent/dockerclient/dockerapi/docker_client.go) — the out-of-memory error is attached to the container.
- [Task cannot pull image](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/task_cannot_pull_image.html) — `CannotPullContainerError` root causes (network, IAM/execution role, DockerHub rate quota, bad tag, cross-account image, full filesystem).
- [Resource initialization error](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/resource-initialization-error.html) — `ResourceInitializationError` (Fargate cannot pull registry auth / connectivity to ECR).
- [Out of memory](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/out-of-memory.html) — `container killed due to memory usage` message and memory-limit cause.
- [Troubleshoot unhealthy checks ecs](https://repost.aws/knowledge-center/troubleshoot-unhealthy-checks-ecs) — `Task failed ELB health checks in (target-group ...)`, grace period, target group port/path, `aws elbv2 describe-target-health`, `health-check-grace-period-seconds` on `update-service`.
- [Troubleshoot service load balancers](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/troubleshoot-service-load-balancers.html) — service load-balancer / health-check-grace-period guidance for services that never reach steady state.
