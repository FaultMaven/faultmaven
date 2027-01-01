---
id: "aws-secrets-manager-throttling"
title: "AWS Secrets Manager RateExceeded Throttling"
domain: security
service: aws-secrets-manager
symptom_class: [timeout, service_unavailable]
severity: high
scope: global
version: "2.0.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [aws, secrets-manager, throttling, rate-limit, caching, sdk, lambda-extension]
difficulty: intermediate
---

## Symptom Recognition

Applications receive `ThrottlingException` from the AWS Secrets Manager API:

```text
An error occurred (ThrottlingException) when calling the GetSecretValue operation: Rate exceeded
```

```text
botocore.exceptions.ClientError: An error occurred (ThrottlingException) when calling
the GetSecretValue operation (reached max retries: 4): Rate exceeded
```

CloudTrail may show `errorCode: ThrottlingException` on `secretsmanager.amazonaws.com` events. The CloudWatch usage metric `CallCount` (namespace `AWS/Usage`, resource `GetSecretValue`) rises towards the service quota. Application response latency increases as SDK retry loops execute before ultimately failing.

## Applicability

Applies to all AWS accounts using AWS Secrets Manager in any region. Affects all runtimes and AWS SDKs (boto3, SDK for Java, SDK for JavaScript, AWS CLI, etc.); the retry defaults quoted are those of boto3 1.45. The commands are written for AWS CLI v2 in a shell with GNU `date` (`date -d` fails on macOS/BSD); Cause C uses `kubectl` on `apps/v1` Deployments. Diagnosis requires `cloudtrail:LookupEvents`, `cloudwatch:GetMetricStatistics` and permission for `cloudwatch list-metrics` and `service-quotas list-service-quotas`; no step reads a secret's value. Throttling quotas are per-account per-region and apply to cross-account callers based on the calling account's quota, not the secret owner's account.

## Diagnostic Steps

### Step 1: Search CloudTrail for Secrets Manager ThrottlingException events

```bash
aws cloudtrail lookup-events \
  --lookup-attributes AttributeKey=EventSource,AttributeValue=secretsmanager.amazonaws.com \
  --start-time "$(date -u -d '15 minutes ago' +%Y-%m-%dT%H:%M:%SZ)" \
  --end-time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --max-items 5000 \
  --query 'Events[?contains(CloudTrailEvent, `ThrottlingException`)].{Time:EventTime,Event:CloudTrailEvent}' \
  --output json
```

Expected output: JSON array of the events, among the 5,000 most recent of the window, whose record contains `ThrottlingException`. The `userIdentity.arn` field identifies which principals are being throttled. An empty array does not show that no call was throttled: the search covers only those 5,000 events, and no AWS page says that a throttled Secrets Manager call is recorded in the event history. The application's own errors (Symptom Recognition) are the evidence. The lookup returns 50 events per request at no more than two requests per second, so an unbounded search of a busy hour does not finish.

### Step 2: Measure GetSecretValue API call rate against quota

```bash
# API call counts are usage metrics: namespace AWS/Usage, metric CallCount.
# Print the metric's dimensions first and use exactly the values printed:
aws cloudwatch list-metrics --namespace AWS/Usage --metric-name CallCount \
  --dimensions Name=Resource,Value=GetSecretValue
aws cloudwatch get-metric-statistics \
  --namespace AWS/Usage \
  --metric-name CallCount \
  --start-time "$(date -u -d '1 hour ago' +%Y-%m-%dT%H:%M:%SZ)" \
  --end-time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --period 60 \
  --statistics Sum \
  --dimensions '[{"Name":"Service","Value":"Secrets Manager"},{"Name":"Type","Value":"API"},{"Name":"Resource","Value":"GetSecretValue"},{"Name":"Class","Value":"None"}]' \
  --query 'sort_by(Datapoints,&Timestamp)[].[Timestamp,Sum]' \
  --output table
```

Expected output: `Sum` values per 60-second period, oldest first. Divide by 60 to get requests per second. Values approaching 10,000 RPS indicate quota pressure. An empty result means the dimensions do not match the ones `list-metrics` printed (every dimension must be given), not that there were no calls. No AWS page says whether throttled calls are counted.

### Step 3: Identify top callers by IAM principal

```bash
aws cloudtrail lookup-events \
  --lookup-attributes AttributeKey=EventName,AttributeValue=GetSecretValue \
  --start-time "$(date -u -d '15 minutes ago' +%Y-%m-%dT%H:%M:%SZ)" \
  --end-time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --max-items 5000 \
  --query 'Events[].CloudTrailEvent' \
  --output json | python3 -c "
import sys, json, collections
events = [json.loads(s) for s in json.load(sys.stdin)]
def who(e):
    u = e.get('userIdentity', {})
    return u.get('sessionContext', {}).get('sessionIssuer', {}).get('arn') or u.get('arn', 'unknown')
counts = collections.Counter(who(e) for e in events)
[print(f'{c}\t{a}') for a, c in counts.most_common(10)]
"
```

Expected output: tab-separated count and ARN lines, most frequent first, over the 5,000 most recent `GetSecretValue` events of the window (a sample, not a total). The ARN is the role behind an assumed-role session, else the caller's own. A single role with disproportionately high call counts indicates a workload missing client-side caching, or a Lambda function (Cause B).

### Step 4: Check whether the application uses the caching library

```bash
pip show aws-secretsmanager-caching 2>/dev/null \
  && echo "Caching library INSTALLED" \
  || echo "Caching library NOT INSTALLED"
```

Expected output: run it in the application's own Python environment (its image or virtualenv), not on a workstation. `Caching library INSTALLED` means the library is available but may not be wired in. `NOT INSTALLED` means only that this environment lacks the AWS caching library: the application may cache by other means, and the check says nothing about an application in another language. Read the code path that calls `GetSecretValue`.

### Step 5: Inspect the effective SDK retry mode and max-attempts

```bash
env | grep -Ei 'retry|max_attempt|AWS_RETRY'
```

Expected output: `AWS_RETRY_MODE=standard` or `adaptive` is correct. No output means only that the environment sets neither: the mode can also come from `retry_mode`/`max_attempts` in `~/.aws/config` or from a `Config` object in code (code wins, then the environment, then the file). With none set, current boto3 (1.45) uses `standard` with 3 attempts; boto3 releases from before that change default to `legacy` (5 attempts, exponential backoff, no retry quota): check the Retries page for the installed version (`pip show boto3`). `AWS_MAX_ATTEMPTS` values above 10 can significantly worsen burst throttling.

### Step 6: Check the GetSecretValue service quota

```bash
aws service-quotas list-service-quotas \
  --service-code secretsmanager \
  --query 'Quotas[?contains(QuotaName, `GetSecretValue`)].{QuotaCode:QuotaCode,QuotaName:QuotaName,Value:Value,Adjustable:Adjustable}' \
  --output table
```

Expected output: the quotas whose name contains `GetSecretValue`; the row `Rate of GetSecretValue API requests` shows the quota value (10,000 RPS) and `Adjustable`; the quotas page marks this quota as not adjustable. An empty table means Service Quotas lists no quota under that name in this Region, not that there is no limit: the quotas page's figure stands.

## Causes

### Cause A: No client-side caching on a high-throughput workload

**Statement:** The application calls `GetSecretValue` on every request or function invocation without any in-process cache, multiplying API call rate by request throughput until the account quota is exhausted.

**Chain:**
- root: the application has no in-process secret cache and re-fetches on every request/invocation
- s1: per-request fetching multiplies API call rate by request throughput (e.g. 100 RPS x 10 pods = 1,000 GetSecretValue calls/sec)
- s2: sustained call rate consumes the shared per-region quota (default 10,000 RPS across all secrets and callers)
- D: GetSecretValue calls are throttled — see Symptom Recognition

**Indicators:**
- root: [Step 4] Output is `Caching library NOT INSTALLED`, and the application's code calls `GetSecretValue` per request with no cache of its own
- s1: [Step 3] A single IAM role ARN accounts for the majority of GetSecretValue calls
- s2: [Step 2] Per-60s `Sum` divided by 60 approaches or exceeds 10,000 RPS

**Interventions:**
- **remediation** (root): wire in the Secrets Manager caching library so each process serves secrets from an in-memory cache.

  ```python
  from aws_secretsmanager_caching import SecretCache, SecretCacheConfig
  import boto3

  cache_config = SecretCacheConfig(
      max_cache_size=1000,
      secret_refresh_interval=3600  # seconds; align with rotation schedule
  )
  cache = SecretCache(config=cache_config, client=boto3.client('secretsmanager'))

  # Replace client.get_secret_value() calls:
  secret_value = cache.get_secret_string('my-secret-name')
  ```

  **Verification:** After re-deploying, re-run Step 2. The `CallCount` Sum for `GetSecretValue` should fall sharply (rule of thumb: by 90% or more within minutes); confirm the application logs no further `ThrottlingException`.
- **mitigation** (root): install the caching library so it is available to wire into the application.

  ```bash
  pip install aws-secretsmanager-caching
  ```

  **Risk:** Installing the library still requires a code change and re-deploy to take effect; once wired, secrets remain stale for up to `secret_refresh_interval` seconds after rotation. **Duration:** until the application is updated to use the cache client. **Verification:** re-run Step 4 — output is `Caching library INSTALLED`.

---

### Cause B: Lambda cold-start thundering herd fetching secrets at init

**Statement:** Concurrent Lambda cold starts each call `GetSecretValue` in the initialization scope, creating a simultaneous burst that exceeds the account's Secrets Manager quota.

**Chain:**
- root: the function retrieves secrets in global init scope (outside the handler), so the fetch runs on every cold start
- s1: a traffic burst or autoscaling event triggers hundreds of concurrent cold starts within seconds
- s2: execution environments share no state, so every cold start issues its own GetSecretValue call
- D: the burst, added to the account's other calls, exceeds 10,000 per second and is throttled — see Symptom Recognition

**Indicators:**
- root: [Step 3] The top callers are Lambda execution roles, and the function's code fetches the secret outside the handler
- s1: [Symptom] `ThrottlingException` errors correlate with Lambda concurrency spikes
- s2: [Step 1] CloudTrail shows `ThrottlingException` clustered at cold-start timestamps

**Interventions:**
- **defensive_fix** (s2): add the AWS Parameters and Secrets Lambda Extension and read from its endpoint instead of the SDK. Its cache is per execution environment: warm invocations stop fetching, but every cold start still fetches once. Both updates change the function; its owner decides.

  ```bash
  # --layers replaces the whole list: print it first
  aws lambda get-function-configuration --function-name my-function \
    --query 'Layers[].Arn'
  # Repeat each ARN printed, then the extension's ARN for your Region and architecture
  aws lambda update-function-configuration \
    --function-name my-function \
    --layers <existing-layer-arn> \
      arn:aws:lambda:us-east-1:177933569100:layer:AWS-Parameters-and-Secrets-Lambda-Extension:171
  aws lambda wait function-updated --function-name my-function
  ```

  ```bash
  # Only for a TTL other than the default 300 s. --environment replaces every
  # variable: save them to a private file (may hold secrets)
  (umask 077; aws lambda get-function-configuration --function-name my-function \
    --query '{Variables:Environment.Variables}' --output json > env.json)
  # Add "SECRETS_MANAGER_TTL": "<0-300>" to env.json, keep the rest, then:
  aws lambda update-function-configuration \
    --function-name my-function --environment file://env.json \
    --query LastUpdateStatus
  aws lambda wait function-updated --function-name my-function; rm env.json
  ```

  ```python
  import os, json, requests

  def get_secret(secret_name):
      url = f"http://localhost:2773/secretsmanager/get?secretId={secret_name}"
      headers = {"X-Aws-Parameters-Secrets-Token": os.environ["AWS_SESSION_TOKEN"]}  # SnapStart: read it from the SDK
      return json.loads(requests.get(url, headers=headers).text)["SecretString"]
  ```

  **Verification:** the `wait` ends with no error; `env.json` is gone. Under load the Step 2 `CallCount` rises with new execution environments, not with invocations.

---

### Cause C: Microservice fleet rolling restart fetching secrets simultaneously

**Statement:** A Kubernetes rolling deployment or autoscaling event starts many application pods at once, each fetching secrets before serving traffic, concentrating `GetSecretValue` calls into a short burst.

**Chain:**
- root: a rolling deployment or HPA scale-out starts many pods within a short window (e.g. `maxSurge: 100%`, no inter-pod delay)
- s1: each pod fetches its secrets during initialization, before the readiness probe passes
- s2: with no caching, the concurrent fetches concentrate (e.g. 50 pods x N secrets) into a few seconds
- D: the burst, added to the account's other calls in the Region, exceeds the quota (10,000 `GetSecretValue` per second) and is throttled — see Symptom Recognition

**Indicators:**
- root: [Symptom] `ThrottlingException` errors correlate with deployment or HPA scale events visible in Kubernetes events
- s1: [Step 1] CloudTrail ThrottlingException timestamps align with pod startup timestamps

**Interventions:**
- **defensive_fix** (s1): set `minReadySeconds` so each batch of new pods must stay ready that long before the rollout moves on; pods of one batch still start together, and a value below the current one speeds the rollout up. The Deployment's owner decides; the patch itself restarts no pod.

  ```bash
  # Current value (empty means 0); set a higher one
  kubectl get deployment my-app -o jsonpath='{.spec.minReadySeconds}'
  # A new pod counts as available only after being ready for minReadySeconds
  kubectl patch deployment my-app -p \
    '{"spec":{"minReadySeconds":<seconds>}}'
  ```

  **Verification:** Monitor `GetSecretValue` call rate in CloudWatch during the next deployment. The rate should stay well below the quota throughout the rollout.
- **mitigation** (root): slow the rollout surge so fewer pods initialize concurrently. Read the current values first (25% and 25% are the defaults) and set values below the ones printed, not both 0. The Deployment's owner decides; the patch itself restarts no pod.

  ```bash
  kubectl get deployment my-app -o jsonpath='{.spec.strategy}'
  kubectl patch deployment my-app -p \
    '{"spec":{"strategy":{"rollingUpdate":{"maxSurge":"<n>%","maxUnavailable":"<m>%"}}}}'
  ```

  **Risk:** Slower rollout increases total deployment time. It acts on rolling updates only: an HPA scale-out is not slowed. **Duration:** permanent deployment config change; also address the root cause by adding caching (see Cause A). **Verification:** the next rollout completes without `ThrottlingException` in the application's logs.

---

### Cause D: Secret rotation storm saturating read and write quotas

**Statement:** Multiple secrets scheduled to rotate in the same window run their rotation Lambdas concurrently, generating simultaneous `GetSecretValue`, `PutSecretValue`, and `DescribeSecret` calls that saturate burst capacity across multiple API operation types.

**Chain:**
- root: many secrets are scheduled to rotate in the same window, so their rotation Lambdas run concurrently
- s1: each rotation Lambda calls GetSecretValue, PutSecretValue and UpdateSecretVersionStage (usually DescribeSecret and GetRandomPassword too), each against its own quota
- s2: write APIs (PutSecretValue and UpdateSecretVersionStage share 50 RPS) have a far lower quota than reads, so even moderate concurrency saturates them
- s3: aggressive rotation-Lambda retries re-fire the same calls, making the burst self-reinforcing
- D: rotation read/write calls are throttled — see Symptom Recognition

**Indicators:**
- root: [Step 1] CloudTrail shows several `RotationStarted` events in the same window (Step 1 with `AttributeKey=EventName,AttributeValue=RotationStarted`, no `--query`), and the errors name `PutSecretValue` or `UpdateSecretVersionStage`, not only `GetSecretValue`
- s2: [Step 2] Re-run Step 2 with the resource `PutSecretValue` (and `UpdateSecretVersionStage`, which shares its quota) — the Sums together, divided by 60, approach 50 RPS

**Interventions:**
- **remediation** (root): stagger rotation schedules across distinct hours/days so no window runs many rotations at once. `rotate-secret` rotates the secret at once unless `--no-rotate-immediately` is given: that changes the credential for every client of the secret and adds to the storm. Each secret's owner decides its schedule.

  ```bash
  # Current schedule and next rotation (repeat per secret; keep the output for the undo)
  aws secretsmanager describe-secret --secret-id my-secret-1 \
    --query '{Rules:RotationRules,Next:NextRotationDate,Fn:RotationLambdaARN}'
  # Stagger secrets across different hours/days using cron expressions
  aws secretsmanager rotate-secret \
    --secret-id my-secret-1 \
    --rotation-rules '{"ScheduleExpression":"cron(0 2 1 * ? *)","Duration":"2h"}' \
    --no-rotate-immediately

  aws secretsmanager rotate-secret \
    --secret-id my-secret-2 \
    --rotation-rules '{"ScheduleExpression":"cron(0 8 15 * ? *)","Duration":"2h"}' \
    --no-rotate-immediately
  ```

  **Risk:** Even with `--no-rotate-immediately`, Secrets Manager runs the rotation function's `testSecret` step once (an `AWSPENDING` version is created and removed). The call fails for a secret with no rotation function. Undo: the same command with the `Rules` printed first.

  **Verification:** `describe-secret` shows the new `Rules`; in the next rotation window the rotation functions' logs show no `ThrottlingException` (an empty CloudTrail search alone proves nothing: Step 1).

---

### Cause E: SDK retry amplification sustaining the throttle cascade

**Statement:** The application's AWS SDK runs in `legacy` retry mode or with an excessive `max_attempts` value, so each throttled request is retried several times with no retry quota to stop it; the retries re-trigger throttling and prolong an event that another Cause started.

**Chain:**
- root: the SDK uses `legacy` retry mode (or `AWS_MAX_ATTEMPTS` > 10), which has no standardized retry quota
- s1: every throttled call is retried (boto3 legacy: up to 5 attempts, exponential backoff from a random base), and clients keep retrying at full rate while the service is throttling
- s2: the retry traffic re-triggers throttling, sustaining the event far longer than necessary
- D: ThrottlingException persists in rapid bursts from the same ARN — see Symptom Recognition

**Indicators:**
- root: [Step 5] the effective retry mode is `legacy` (set explicitly, or unset on a boto3 release whose default is still `legacy`), or the effective `max_attempts` is above 10
- s2: [Step 1] CloudTrail shows repeated ThrottlingException entries from the same ARN within seconds of each other

**Interventions:**
- **remediation** (root): configure `standard` retry mode (truncated exponential backoff with jitter and a retry token bucket) in the SDK client.

  ```python
  import boto3
  from botocore.config import Config

  config = Config(retries={"mode": "standard", "total_max_attempts": 3})  # 3 is the default; never above the value Step 5 found
  client = boto3.client("secretsmanager", config=config)
  ```

  **Verification:** after the application's owner has redeployed it with the new retry config, its logs no longer show rapid consecutive `ThrottlingException` errors.
- **mitigation** (root): set `standard` retry mode via environment variables without a code change (a `Config` object in code still overrides them; the process must be restarted with them set, which its owner schedules).

  ```bash
  export AWS_RETRY_MODE=standard
  export AWS_MAX_ATTEMPTS=3   # total attempts; 3 is the default. Never above the value Step 5 found
  ```

  **Risk:** `standard` mode increases latency for throttled requests (up to 20 s backoff per retry) — intentional, to prevent retry storms; fewer attempts surface more errors to the caller; do not switch to `adaptive` for clients shared across unrelated secrets, as its rate limiter can delay even the first request. **Duration:** permanent — set in the application environment or SDK config file. **Verification:** re-run Step 5 — `AWS_RETRY_MODE=standard` is present.

---

### Cause Z: Unidentified

**Statement:** [Default] Throttling cause is not identifiable from available diagnostic output (e.g. a new workload in the same account and Region not yet visible in historical CloudTrail).

**Indicators:**
- [Default]

**Interventions:**
- **mitigation** (D): capture a full diagnostic snapshot (CloudTrail event IDs, the `AWS/Usage` `CallCount` series of Step 2, Steps 1–6 output) and escalate to AWS Support / the SME. Do not plan on a quota increase: the quotas page marks every Secrets Manager request rate, `GetSecretValue` included, as not adjustable. Record what the account's quota is:

  ```bash
  aws service-quotas list-service-quotas \
    --service-code secretsmanager \
    --query 'Quotas[?contains(QuotaName, `GetSecretValue`)].{QuotaName:QuotaName,Value:Value,Adjustable:Adjustable}'
  ```

  **Risk:** none (read-only). Where `Adjustable` is `false` the quota value cannot be increased; only a lower call rate (caching, Cause A) ends the throttling. **Duration:** until the SME identifies the root cause. **Verification:** the application logs no further `ThrottlingException`.

## Prevention

1. **Always use the Secrets Manager caching library** in production applications. Configure `secret_refresh_interval` to match the rotation schedule (1–24 hours is typical). Available for Python, Java, .NET, Go, and Rust.

2. **Add the AWS Parameters and Secrets Lambda Extension** to all Lambda functions that access Secrets Manager. Default TTL is 300 seconds; set `SECRETS_MANAGER_TTL` to a value lower than your rotation window.

3. **Use `standard` retry mode in all AWS SDKs.** Set `AWS_RETRY_MODE=standard` in the environment or configure via `Config(retries={"mode": "standard"})` in boto3. Never leave `legacy` mode in place for production workloads.

4. **Stagger Kubernetes rollouts** by keeping `maxSurge` at or below its default of 25% and setting `minReadySeconds` (for example 10) to reduce simultaneous pod-startup secret fetch bursts.

5. **Stagger secret rotation schedules** using distinct cron expressions so that no more than 5 secrets rotate within the same hour.

6. **Set a CloudWatch alarm on the `GetSecretValue` call rate** (70% of 10,000 per second over one minute; no AWS page lists a Secrets Manager throttling metric). Use the dimensions that `list-metrics` prints in Step 2. `put-metric-alarm` overwrites an existing alarm of the same name.

   ```bash
   aws cloudwatch put-metric-alarm \
     --alarm-name SecretsManagerGetSecretValueRate \
     --metric-name CallCount \
     --namespace AWS/Usage \
     --statistic Sum \
     --period 60 \
     --threshold 420000 \
     --comparison-operator GreaterThanThreshold \
     --dimensions '[{"Name":"Service","Value":"Secrets Manager"},{"Name":"Type","Value":"API"},{"Name":"Resource","Value":"GetSecretValue"},{"Name":"Class","Value":"None"}]' \
     --evaluation-periods 1 \
     --alarm-actions arn:aws:sns:us-east-1:123456789012:ops-alerts
   ```

7. **Monitor quota headroom**: the alarm of item 6 fires when the `GetSecretValue` call rate exceeds 70% of the quota. The quota is not adjustable, so the lead time is for reducing calls (caching), not for a quota request.

## Sources

- [AWS Secrets Manager quotas — AWS Secrets Manager User Guide](https://docs.aws.amazon.com/secretsmanager/latest/userguide/reference_limits.html) — quota values, throttling error types, backoff guidance; priority 1
- [Use caching to retrieve secrets — AWS Secrets Manager best practices](https://docs.aws.amazon.com/secretsmanager/latest/userguide/best-practices.html) — caching library list, rotation best practices; priority 1
- [Use Secrets Manager secrets in Lambda functions — AWS Lambda Developer Guide](https://docs.aws.amazon.com/lambda/latest/dg/with-secrets-manager.html) — Lambda extension setup, environment variables (SECRETS_MANAGER_TTL default 300 s, port 2773, cache size 1000), code examples for Python/Node/Java; priority 1
- [Retry behavior — AWS SDKs and Tools Reference Guide](https://docs.aws.amazon.com/sdkref/latest/guide/feature-retry-behavior.html) — retry modes (legacy/standard/adaptive), max_attempts defaults, exponential backoff with jitter algorithm; priority 1
- [Retries — Boto3 documentation](https://boto3.amazonaws.com/v1/documentation/api/latest/guide/retries.html) — boto3's default mode and attempt counts, `max_attempts` against `total_max_attempts`; priority 1
- [Monitor AWS Secrets Manager with Amazon CloudWatch — AWS Secrets Manager User Guide](https://docs.aws.amazon.com/secretsmanager/latest/userguide/monitoring-cloudwatch.html) — API calls are usage metrics (`AWS/Usage`); priority 1
- [Using Parameter Store parameters in AWS Lambda functions — AWS Systems Manager User Guide](https://docs.aws.amazon.com/systems-manager/latest/userguide/ps-integration-lambda-extensions.html) — the extension's layer ARNs per Region and architecture, its environment variables and per-instance cache; priority 1
