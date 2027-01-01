---
id: "ecs-service-placement-failure"
title: "AWS ECS service unable to place tasks (insufficient resources, ENI/port/constraint exhaustion)"
domain: compute
service: aws-ecs
symptom_class: [scheduling_failure]
severity: high
scope: global
version: "1.0.1"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [ecs, task-placement, resource-cpu, resource-memory, resource-eni, capacity-provider]
difficulty: intermediate
---

## Symptom Recognition

- Service event (ECS console "Events" tab / `describe-services`):
  `(service my-service) was unable to place a task because no container instance met all of its requirements.`
- `runningCount` stays below `desiredCount`; the service never reaches steady state and does not emit `has reached a steady state.`
- New deployments hang; tasks never leave `PENDING`, or with capacity providers never leave `PROVISIONING`.
- Variant root-cause phrasing in the same event stream:
  - `...has insufficient CPU units available.`
  - A reason naming a memory shortage (AWS documents the failure reason `RESOURCE:MEMORY`; the only full sentences it prints are the CPU one above, the port one below and `encountered error "AGENT"`, a disconnected container agent)
  - `...is already using a port required by your task.`
  - A reason naming an ENI / network interface shortage, documented as the failure reason `RESOURCE:ENI` (awsvpc network mode; AWS documents no fixed sentence for it)
  - No instance satisfied a `memberOf` placement constraint expression.

## Applicability

- Amazon ECS on EC2 launch type (capacity owned by you). Fargate-launch services do not hit container-instance resource/ENI/port exhaustion; for Fargate placement failures see `TaskFailedToStart`/subnet-IP exhaustion instead.
- Container agent 1.28.1+ and `ecs-init` 1.28.1-2+ required for ENI trunking (`awsvpcTrunking`).
- Required IAM (read): `ecs:DescribeServices`, `ecs:ListContainerInstances`, `ecs:DescribeContainerInstances`, `ecs:DescribeTaskDefinition`, `ecs:DescribeTasks`, `ecs:DescribeCapacityProviders`, `ecs:DescribeClusters`, `ecs:ListAttributes`, `autoscaling:DescribeAutoScalingGroups`. The Interventions need write permissions as well (the ECS and Auto Scaling actions named like each command, e.g. `ecs:UpdateService`, `autoscaling:SetDesiredCapacity`).
- Tools: AWS CLI v2 (`aws ecs`, `aws autoscaling`).
- Environment: `export CLUSTER=my-cluster SERVICE=my-service` before running the commands below.

## Diagnostic Steps

### Step 1: Read the service events to capture the exact placement-failure reason

```bash
aws ecs describe-services --cluster "$CLUSTER" --services "$SERVICE" \
  --query 'services[0].{desired:desiredCount,running:runningCount,pending:pendingCount,events:events[0:5].message}' \
  --output json
```

Expected output: `desired` > `running`, and an `events` message containing `was unable to place a task because no container instance met all of its requirements`. Note any trailing reason (CPU / memory / port / ENI / constraint / agent).

### Step 2: Read the task definition's resource requirements

```bash
TD=$(aws ecs describe-services --cluster "$CLUSTER" --services "$SERVICE" \
  --query 'services[0].taskDefinition' --output text)
aws ecs describe-task-definition --task-definition "$TD" \
  --query 'taskDefinition.{taskCpu:cpu,taskMem:memory,netMode:networkMode,
    containers:containerDefinitions[].{name:name,cpu:cpu,mem:memory,memRes:memoryReservation,
    ports:portMappings},constraints:placementConstraints}' --output json
# constraints set on the service itself are not in the task definition:
aws ecs describe-services --cluster "$CLUSTER" --services "$SERVICE" \
  --query 'services[0].placementConstraints' --output json
```

Expected output: per-task and per-container `cpu` (1024 units = 1 vCPU), `memory`/`memoryReservation` (MiB), `networkMode`, host `portMappings`, and any `placementConstraints` of the task definition; then those of the service.

### Step 3: Inspect remaining resources on every container instance

```bash
aws ecs list-container-instances --cluster "$CLUSTER" --query 'containerInstanceArns' --output text \
| tr '\t' '\n' | xargs -r -n 100 aws ecs describe-container-instances --cluster "$CLUSTER" --container-instances \
  --query 'containerInstances[].{arn:containerInstanceArn,status:status,agent:agentConnected,
    running:runningTasksCount,
    remCPU:remainingResources[?name==`CPU`].integerValue|[0],
    remMEM:remainingResources[?name==`MEMORY`].integerValue|[0],
    usedPorts:remainingResources[?name==`PORTS`].stringSetValue|[0]}' --output table
```

Expected output: one row per registered container instance. `remCPU` (CPU units) and `remMEM` (MiB) are what is left for new tasks; `usedPorts` lists reserved host ports (defaults 22, 2375, 2376, 51678-51680 plus task host ports). One call accepts at most 100 instances (`-n 100`), so a larger cluster prints several tables.

### Step 4: Check container-instance attributes against the placement constraints

```bash
aws ecs list-container-instances --cluster "$CLUSTER" --query 'containerInstanceArns' --output text \
| tr '\t' '\n' | xargs -r -n 100 aws ecs describe-container-instances --cluster "$CLUSTER" --container-instances \
  --query 'containerInstances[].{arn:containerInstanceArn,
    attrs:attributes[?starts_with(name,`ecs.capability`)==`false`].{n:name,v:value}}' --output json
```

Expected output: the built-in attributes (`ecs.instance-type`, `ecs.availability-zone`, `ecs.ami-id`, `ecs.os-type`, ...) and any custom attributes per instance, without the `ecs.capability.*` entries. Compare against the `memberOf` expression(s) from Step 2; if no instance matches, the constraint excludes all of them.

### Step 5: Check the capacity provider / Auto Scaling group (if used)

```bash
aws ecs describe-services --cluster "$CLUSTER" --services "$SERVICE" \
  --query 'services[0].capacityProviderStrategy' --output json
ASG=$(aws ecs describe-capacity-providers --capacity-providers \
  $(aws ecs describe-services --cluster "$CLUSTER" --services "$SERVICE" \
    --query 'services[0].capacityProviderStrategy[0].capacityProvider' --output text) \
  --query 'capacityProviders[0].autoScalingGroupProvider.autoScalingGroupArn' --output text)
aws autoscaling describe-auto-scaling-groups --query \
  "AutoScalingGroups[?AutoScalingGroupARN=='$ASG' || AutoScalingGroupName=='$ASG'].{name:AutoScalingGroupName,min:MinSize,max:MaxSize,desired:DesiredCapacity,inService:Instances[?LifecycleState=='InService']|length(@)}" \
  --output table
```

Expected output: the strategy plus the ASG's `name`/`min`/`max`/`desired`/`inService` for the FIRST capacity provider of the service's strategy (repeat with `[1]`, `[2]` for the others). `max:0` or `desired==max` with capacity still short means managed scaling cannot add instances. A strategy of `null` means the service was created with a launch type and uses no capacity provider: the group query then finds nothing and Cause E does not apply.

## Causes

### Cause A: Task CPU/memory request exceeds the largest free slot on any instance
**Statement:** The task definition's reserved CPU units and/or memory (MiB) are larger than the `remainingResources` on every registered container instance, so the scheduler finds no instance with a free slot.
**Chain:**
- root: per-task or per-container CPU/memory reservation exceeds every instance's free capacity
- s1: each instance is filtered out in the resource-matching phase (CPU/GPU/memory/port filter)
- D: service emits the placement-failure event and `runningCount` < `desiredCount`
**Indicators:**
- root: [Step 2] task/container `cpu`/`memory` value is greater than every instance's `remCPU`/`remMEM` from Step 3 (e.g. task `cpu:1024` but every `remCPU` < 1024)
- root: [Step 1] event reason names insufficient CPU or a memory shortage
- s1: [Step 3] every row shows `remCPU`/`remMEM` below the Step 2 requirement
**Interventions:**
- **remediation** (root): right-size the task so it fits an instance, or run on larger instances. Lower the reservation in the task definition, register a new revision, and update the service. **Risk:** the new revision starts a rolling deployment that replaces every running task of the service under its deployment configuration (`minimumHealthyPercent`/`maximumPercent`); new tasks need room beside the old ones unless `minimumHealthyPercent` is below 100. `taskdef.json` must hold the complete definition, not only the changed fields. Undo: `update-service` to the earlier `family:revision` (`$TD` from Step 2).

  ```bash
  aws ecs register-task-definition --cli-input-json file://taskdef.json   # cpu/memory lowered
  aws ecs update-service --cluster "$CLUSTER" --service "$SERVICE" \
    --task-definition "$(aws ecs describe-task-definition --task-definition "$TD" --query 'taskDefinition.family' --output text)"
  ```

  **Verification:** re-run Step 1; `running` reaches `desired` and a `has reached a steady state.` event appears.
- **mitigation** (s1): add capacity by raising the ASG desired count (or launch an instance) so a fitting slot exists.

  ```bash
  aws autoscaling set-desired-capacity --auto-scaling-group-name "<asg-name>" --desired-capacity <N+1>   # N = current desired; not above MaxSize (Step 5)
  ```

  **Risk:** higher EC2 spend; over-provisioning if the real fix is right-sizing; a group under ECS managed scaling may be scaled back by ECS. **Duration:** until the task definition is right-sized or load drops. **Verification:** re-run Step 3; at least one instance shows `remCPU`/`remMEM` >= the Step 2 requirement.

### Cause B: Required host port is already reserved on every candidate instance
**Statement:** The task uses `bridge`/`host` network mode with a fixed host `containerPort`/`hostPort`, and that port is already in `remainingResources` PORTS (reserved by another task or a default reserved port) on every instance.
**Chain:**
- root: a fixed host port in the task definition collides with a port already reserved on all instances
- s1: each instance is filtered out in the port-matching phase of placement
- D: service emits the placement-failure event and tasks stay PENDING
**Indicators:**
- root: [Step 2] under `bridge` mode a `portMappings` entry has a fixed `hostPort` (non-zero); under `host` mode every `containerPort` is a fixed host port, whatever `hostPort` shows
- s1: [Step 3] that port appears in every instance's `usedPorts` set
**Interventions:**
- **remediation** (root): use dynamic host port mapping and front the service with an ALB target group. This works in `bridge` network mode only: set `hostPort` to `0` (or omit it) and ECS assigns an ephemeral port. A `host`-mode task cannot have a dynamic port (its host port must be undefined or equal to `containerPort`): it needs one instance per task, or a move to `bridge` or `awsvpc` mode. Register a new revision and update the service. **Risk:** the new revision starts a rolling deployment that replaces every running task of the service under its deployment configuration; clients that use the fixed port directly lose it. `taskdef.json` must hold the complete definition. Undo: `update-service` to the earlier `family:revision`.

  ```bash
  # bridge mode; taskdef.json portMappings: [{ "containerPort": 8080, "hostPort": 0, "protocol": "tcp" }]
  aws ecs register-task-definition --cli-input-json file://taskdef.json
  aws ecs update-service --cluster "$CLUSTER" --service "$SERVICE" --task-definition <family>
  ```

  **Verification:** re-run Step 1; tasks place and reach steady state; the tasks' host ports (`networkBindings` in `aws ecs describe-tasks`) are now from the instance's ephemeral range (`/proc/sys/net/ipv4/ip_local_port_range`; 49153-65535 where that is unavailable).
- **mitigation** (s1): add instances so a host with the port free becomes available.

  ```bash
  aws autoscaling set-desired-capacity --auto-scaling-group-name "<asg-name>" --desired-capacity <N+1>   # N = current desired; not above MaxSize (Step 5)
  ```

  **Risk:** only buys one extra task per added instance; does not scale. **Duration:** until dynamic ports are adopted. **Verification:** re-run Step 3; a new instance shows the required port absent from `usedPorts`.

### Cause C: awsvpc tasks exhausted the per-instance ENI limit
**Statement:** Tasks use `awsvpc` network mode (one ENI per task) and every instance has reached its limit of attached network interfaces, so none can take a new task ENI.
**Chain:**
- root: awsvpc task ENI demand exceeds the per-instance ENI attachment limit on every instance
- s1: no instance has a free ENI attachment point during placement
- D: service emits the placement-failure event and the task is not placed
**Indicators:**
- root: [Step 2] `netMode` is `awsvpc`
- s1: [Step 1] the event names an ENI / network-interface shortage (AWS documents the reason `RESOURCE:ENI` but no fixed sentence: do not match on exact wording)
- s1: [Step 3] as a rule of thumb, the `running` task count per instance is at that instance type's ENI ceiling (e.g. 2 awsvpc tasks on a c5.large without trunking)
**Interventions:**
- **remediation** (root): enable ENI trunking (`awsvpcTrunking`) so supported instances get a higher ENI limit. Only instances launched AFTER enabling it get the trunk interface.

  ```bash
  # only after the checks under Risk below
  aws ecs put-account-setting-default --name awsvpcTrunking --value enabled
  # then replace the instances, new one first
  aws autoscaling start-instance-refresh --auto-scaling-group-name "<asg-name>" \
    --preferences '{"MinHealthyPercentage":100,"MaxHealthyPercentage":110}'
  ```

  **Risk:** the refresh terminates and replaces EVERY instance in the group (`aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names "<asg-name>"` lists them): tasks on a terminated instance stop, and its instance store and every EBS volume deleted on termination (by default those attached at launch) are lost for good (`cancel-instance-refresh` only stops further replacements). On instances protected from scale-in it waits an hour, then fails. The setting reaches every new supported instance in the account and Region; undo it with `--value disabled`. Before either command the account's ECS owner agrees and you confirm: the instance type supports trunking, the instances are not in shared subnets, resource-based IPv4 DNS requests are off, no task keeps data on an instance's own disks, and the services tolerate a rolling replacement. Otherwise only scale out.

  **Verification:** `aws ecs list-attributes --cluster "$CLUSTER" --target-type container-instance --attribute-name ecs.awsvpc-trunk-id` lists the new instances; re-run Step 1 for steady state.
- **mitigation** (s1): scale the ASG out so more instances are available.

  ```bash
  aws autoscaling set-desired-capacity --auto-scaling-group-name "<asg-name>" --desired-capacity <N+1>   # N = current desired; not above MaxSize (Step 5)
  ```

  **Risk:** linear, expensive scaling around the low default ENI cap. **Duration:** until trunking is enabled and instances are refreshed. **Verification:** re-run Step 3; new instances host additional awsvpc tasks and no new ENI event appears.

### Cause D: A placement constraint excludes every container instance
**Statement:** A `memberOf` placement constraint expression (or required custom attribute) on the service/task definition matches no registered container instance, so the constraint-matching phase eliminates all candidates.
**Chain:**
- root: the placement constraint expression references an attribute no instance carries
- s1: the constraint-matching phase returns zero eligible instances
- D: service emits the placement-failure event despite free CPU/memory existing
**Indicators:**
- root: [Step 2] a `constraints` entry of type `memberOf` with an `expression` (e.g. `attribute:ecs.instance-type == c5.xlarge`), in the task definition or on the service itself (Step 2 prints both)
- s1: [Step 4] no instance's `attrs` satisfy that expression
- s1: [Step 3] instances have ample `remCPU`/`remMEM` yet tasks still do not place (resources are not the limiter)
**Interventions:**
- **remediation** (root): fix the constraint to match real attributes, or add the attribute to instances. Correct the expression in the task/service definition. First ask its owner why it exists (licence, isolation, hardware): relaxing it lets tasks run where it kept them out.

  ```bash
  # Option 1: relax/correct the expression in taskdef placementConstraints, then:
  aws ecs register-task-definition --cli-input-json file://taskdef.json
  aws ecs update-service --cluster "$CLUSTER" --service "$SERVICE" --task-definition <family>
  # Option 2: the constraint is on the service; list EVERY constraint to keep:
  aws ecs update-service --cluster "$CLUSTER" --service "$SERVICE" \
    --placement-constraints '[{"type":"memberOf","expression":"<corrected expression>"}]'
  # Option 3: give one instance the custom attribute the constraint tests:
  aws ecs put-attributes --cluster "$CLUSTER" \
    --attributes name=<attr>,value=<val>,targetType=container-instance,targetId=<container-instance-id>
  ```

  **Risk:** Option 1 starts a rolling deployment that replaces every running task of the service; `taskdef.json` must hold the complete definition; undo with `update-service` to the earlier `family:revision`. Option 2 replaces the service's whole constraint list and starts no deployment, but in a `DAEMON` service the scheduler stops running tasks that do not meet the new list; undo by sending back the list Step 2 printed. Option 3 overwrites an attribute of the same name on that instance and makes it eligible for every task that tests it.

  **Verification:** re-run Step 4; at least one instance now satisfies the expression; re-run Step 1 for steady state.

### Cause E: Capacity provider / Auto Scaling group cannot add fitting instances
**Statement:** The service runs via a capacity provider whose Auto Scaling group has `MaxSize` of 0 (or is already at max), or the task's resource requirements exceed the group's smallest instance type, so managed scaling never adds a usable instance and tasks stay in PROVISIONING.
**Chain:**
- root: ASG cannot scale out usable capacity (MaxSize=0 / at max, or instance type too small for the task)
- s1: managed scaling adds no instance that can host the task
- s2: tasks remain stuck in PROVISIONING
- D: service never reaches desiredCount and emits the placement-failure event
**Indicators:**
- root: [Step 5] ASG `max` is `0`, or `desired == max` while capacity is still short
- root: [Step 2] task `cpu`/`memory` exceeds the capacity of the ASG's smallest instance type
- s2: [Symptom] tasks observed in PROVISIONING and not transitioning to RUNNING (task `lastStatus`, in the console's Tasks tab or `aws ecs describe-tasks`; Step 1 does not show it, its `pending` counts tasks in PENDING)
**Interventions:**
- **remediation** (root): give the ASG headroom and an instance type that fits the task. Raise `MaxSize` (and switch to a larger instance type / a dedicated ASG for large tasks).

  ```bash
  aws autoscaling update-auto-scaling-group --auto-scaling-group-name "<asg-name>" --max-size <N>   # above the current max (Step 5)
  ```

  **Risk:** managed scaling may launch instances up to the new maximum, at their cost. Undo: set the earlier `max` again, not below the current desired capacity. **Verification:** re-run Step 5; `max` > 0 and `inService` grows; re-run Step 1 until steady state. Do not edit the managed scaling policy directly.
- **defensive_fix** (s1): set capacity-provider managed scaling Target Capacity below 100% (e.g. 80%) so the cluster keeps spare capacity and new tasks place immediately. **Risk:** standing extra EC2 cost (at 80 the group runs about a quarter more instances than its tasks need). Read the current values first and keep them for the undo: if `targetCapacity` is already 80 or lower, do not run the change (it would remove spare capacity); if `status` is `DISABLED`, it turns managed scaling on, which lets ECS scale the group in and out. Pass back any other `managedScaling` field shown (step sizes, warmup).

  ```bash
  aws ecs describe-capacity-providers --capacity-providers "<capacity-provider>" \
    --query 'capacityProviders[0].autoScalingGroupProvider.managedScaling'
  # only if the values above allow it (see Risk):
  aws ecs update-capacity-provider --name "<capacity-provider>" \
    --auto-scaling-group-provider managedScaling="{status=ENABLED,targetCapacity=80}"
  ```

  **Verification:** re-run Step 3; instances show spare `remCPU`/`remMEM`, and subsequent placements do not wait on a scale-out.

### Cause Z: Unidentified
**Statement:** The placement failure does not match any cause above (e.g. agent disconnected on instances (`encountered error "AGENT"`, or `agent` false in Step 3), GPU/Elastic Inference requirement, subnet IP exhaustion for awsvpc, or an undiagnosed scheduler condition).
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot and escalate to the ECS/platform SME.

  ```bash
  {
    echo "=== service ==="; aws ecs describe-services --cluster "$CLUSTER" --services "$SERVICE";
    echo "=== task def ==="; aws ecs describe-task-definition --task-definition "$TD";
    echo "=== container instances ==="; aws ecs list-container-instances --cluster "$CLUSTER" --query 'containerInstanceArns' --output text \
      | tr '\t' '\n' | xargs -r -n 100 aws ecs describe-container-instances --cluster "$CLUSTER" --container-instances;
    echo "=== capacity providers ==="; aws ecs describe-clusters --clusters "$CLUSTER" --include ATTACHMENTS SETTINGS;
  } > ecs-placement-snapshot-$(date +%Y%m%dT%H%M%S).txt
  ```

  **Risk:** read-only, but the task definition can hold plaintext environment values: remove secrets before sharing the file. **Duration:** n/a. **Verification:** snapshot file written; attach to the escalation ticket for the SME.

## Prevention

- Right-size task `cpu`/`memory` to leave headroom on the chosen instance type (1024 CPU units = 1 vCPU); avoid requesting a full instance per task.
- Use dynamic host ports (`hostPort: 0`, `bridge` mode) with an ALB target group instead of fixed host ports to avoid port-collision placement failures.
- Enable `awsvpcTrunking` ahead of scaling awsvpc workloads, before the instances launch; existing instances get the trunk ENI only by being replaced (see the Risk in Cause C).
- Keep capacity-provider Target Capacity below 100% (e.g. 80%) so the cluster holds spare capacity for immediate placement; the spare instances are a standing cost.
- Use separate Auto Scaling groups / capacity providers per minimum resource requirement so large tasks always have a fitting instance type; ensure every ASG has `MaxSize` > 0.
- Alert on `DesiredCount > RunningCount` sustained for N minutes (CloudWatch) and on repeated `unable to place a task` service events.

## Sources

- [Service event messages list](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/service-event-messages-list.html) — verbatim "unable to place a task because no container instance met all of its requirements" event, its possible causes, and the CPU, port and AGENT sentences.
- [API failure reasons](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/api_failures_messages.html) — `RESOURCE:MEMORY`, `RESOURCE:ENI`, `AGENT` and the unsatisfied `memberOf` constraint.
- [Task placement](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/task-placement.html) — placement filter order (CPU/GPU/memory/port, then constraints).
- [Task placement constraints](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/task-placement-constraints.html) — `memberOf` placement-constraint behavior and cluster query language.
- [Describe container instances](https://docs.aws.amazon.com/cli/latest/reference/ecs/describe-container-instances.html) and https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_ContainerInstance.html — `registeredResources` vs `remainingResources` (CPU/MEMORY/PORTS), default reserved ports 22/2375/2376/51678-51680.
- [Container instance eni](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/container-instance-eni.html) — per-instance ENI limits, `awsvpcTrunking` (c5.large 3→12 ENIs), agent 1.28.1+ prerequisite, only new instances get trunking, `ecs.awsvpc-trunk-id`, shared subnets not supported.
- [Put account setting default](https://docs.aws.amazon.com/cli/latest/reference/ecs/put-account-setting-default.html) and [start instance refresh](https://docs.aws.amazon.com/cli/latest/reference/autoscaling/start-instance-refresh.html) — scope of the trunking setting; what a refresh replaces and the healthy percentages.
- [Update service](https://docs.aws.amazon.com/cli/latest/reference/ecs/update-service.html) — a new task definition starts a deployment; `--placement-constraints` overrides the existing list.
- [Asg capacity providers](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/asg-capacity-providers.html) and https://docs.aws.amazon.com/AmazonECS/latest/developerguide/cluster-auto-scaling.html — capacity-provider managed scaling, tasks stuck in PROVISIONING when MaxSize=0 or task exceeds smallest instance type, Target Capacity for spare headroom.
- [Troubleshooting](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/troubleshooting.html) — ECS troubleshooting entry point (resource-shortage placement guidance).
