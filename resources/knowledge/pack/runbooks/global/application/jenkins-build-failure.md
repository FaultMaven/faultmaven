---
id: "jenkins-build-failure"
title: "Jenkins build/agent failures: remoting, controller OOM, full workspace, or plugin mismatch"
domain: application
service: jenkins
symptom_class: [deployment_failure, timeout]
severity: high
scope: global
version: "1.0.1"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [agent-disconnect, channel-closed, outofmemoryerror, executor-starvation, no-space-left-on-device]
difficulty: intermediate
---

## Symptom Recognition

- Build console / agent log: `Remote call on JNLP4-connect connection from <host> failed. The channel is closing down or has closed down`
- Controller log: `Ping failed. Terminating the channel <agent>.`
- Controller log: `java.lang.OutOfMemoryError: Java heap space` or `java.lang.OutOfMemoryError: GC overhead limit exceeded`
- Build sits in the build queue with tooltip `(pending—Waiting for next available executor)` and never starts
- Build fails with `java.io.IOException: ... No space left on device` or `OSError: [Errno 28] No space left on device`
- Startup banner: `Some plugins could not be loaded due to unsatisfied dependencies. Fix these issues and restart Jenkins to re-enable these plugins.`

## Applicability

- Jenkins controller 2.4xx LTS or newer; inbound (JNLP4) or SSH agents.
- Required access: admin on `Manage Jenkins` (System Information, System Log, Script Console), shell access to the controller host and the affected agent host.
- Tools: `df`, `free`, `top`/`jstat`, `jcmd`/`jstack`, a browser for `<JENKINS_URL>/manage/`, and read access to `JENKINS_HOME` and agent remoting logs.

## Diagnostic Steps

### Step 1: Inspect the controller log for OOM and agent-disconnect lines

```bash
# systemd install
journalctl -u jenkins --since "1 hour ago" --no-pager | \
  grep -Ei "OutOfMemoryError|Terminating the channel|closing down"
# a log file, where JENKINS_LOG or the start command sets one
grep -Ei "OutOfMemoryError|Terminating the channel|closing down" \
  /var/log/jenkins/jenkins.log 2>/dev/null
```

Expected output: no matching lines on a healthy controller; matches identify OOM or agent-channel termination.

### Step 2: Read the affected agent's connection log

```bash
# In the UI:  <JENKINS_URL>/computer/<AGENTNAME>/log
# On the agent host (inbound agent started via agent.jar):
tail -n 200 /var/log/jenkins-agent/remoting.log 2>/dev/null || \
  tail -n 200 ~/remoting/logs/remoting.log.0
```

Expected output: a clean agent shows `Connected` / `Remoting version: ...`; an unhealthy agent shows `The channel is closing down or has closed down` or the stack trace of a network error (for example a read timeout, a refused connection or an EOF).

### Step 3: Check controller JVM heap usage and GC pressure

```bash
JPID=$(systemctl show -p MainPID --value jenkins)   # the service's own PID; without systemd: pgrep -f 'jenkins\.war', and check it prints ONE pid
# As the user Jenkins runs as, not root:
sudo -u jenkins jcmd "$JPID" GC.heap_info
sudo -u jenkins jstat -gcutil "$JPID" 1000 5   # watch FGC/FGCT columns
```

Expected output: `GC.heap_info` shows `used` well below `capacity`; in `jstat`, `O` (old gen %) is not pinned near 100 and `FGC` (full-GC count) is not climbing every second.

### Step 4: Check disk space on JENKINS_HOME, the workspace, and /tmp

```bash
df -h "$JENKINS_HOME" /tmp                      # controller
df -h /var/lib/jenkins/workspace /tmp           # agent: remote root + tmp
du -sh "$JENKINS_HOME"/workspace/* 2>/dev/null | sort -rh | head
```

Expected output: every filesystem reports `Use%` below ~90% with free space above the node's free-temp-space threshold; no filesystem at `100%`.

### Step 5: Inspect the build queue and executor availability

```bash
# Script Console:  <JENKINS_URL>/manage/script
# Paste:
Jenkins.instance.queue.items.each { println "${it.task.name} :: ${it.why}" }
Jenkins.instance.computers.each { c ->
  println "${c.displayName} online=${c.online} idleExecutors=${c.countIdle()}/${c.numExecutors}" }
```

Expected output: an empty or short queue with healthy reasons; a stuck build prints a `why` such as `Waiting for next available executor` or `<node> is offline`, and an offline/zero-idle node identifies the bottleneck.

### Step 6: Verify plugin load state and versions

```bash
# Script Console:
Jenkins.instance.pluginManager.plugins.findAll { !it.isActive() }.each {
  println "INACTIVE ${it.shortName} ${it.version}" }
Jenkins.instance.pluginManager.failedPlugins.each {
  println "FAILED ${it.name} -> ${it.cause}" }
println "core=" + Jenkins.VERSION
# Also: <JENKINS_URL>/manage/systemInfo  and  <JENKINS_URL>/log/all
```

Expected output: no `INACTIVE`/`FAILED` lines; failures print the unsatisfied dependency (e.g. `Update required: <plugin> (...) to be updated to <version> or higher`) or `Jenkins (X) or higher required`.

## Causes

### Cause A: Network/environment breaks the agent remoting channel (missed pings)

**Statement:** Something on the agent or network path (firewall idle timeout, NAT/proxy drop, sleep, packet loss) silently severs the TCP connection, so the controller's ping gets no reply and it terminates the channel mid-build.
**Chain:**
- root: environment drops or stalls the agent↔controller TCP connection
- s1: ping watchdog gets no reply within the interval and declares the channel dead
- s2: controller terminates the channel; the build's executor is lost
- D: the in-flight build aborts and the symptom error strings appear

**Indicators:**
- root: [Step 2] agent log shows `The channel is closing down or has closed down` or a network error (for example a read timeout), with no OOM line in Step 1 at that time
- s1: [Step 1] controller log shows `Ping failed. Terminating the channel <agent>.`
- s2: [Symptom] build console shows `Remote call on JNLP4-connect connection ... failed. The channel is closing down`

**Interventions:**
- **remediation** (root): remove the external drop — have the network owner raise the firewall/NAT idle timeout on the agent path (their decision; this runbook gives no command for it), and disable sleep on the agent host.

  ```bash
  # On the agent host (Linux). These change the whole host, for every service on it: its owner decides.
  sysctl net.ipv4.tcp_keepalive_time net.ipv4.tcp_keepalive_intvl   # note the current values: they are the undo
  sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target   # undo: systemctl unmask
  sudo sysctl -w net.ipv4.tcp_keepalive_time=120 net.ipv4.tcp_keepalive_intvl=30   # lost at reboot unless in /etc/sysctl.d/
  ```

  **Verification:** re-run Step 1 over the next build cycle — no new `Terminating the channel` lines for that agent; the build completes.
- **defensive_fix** (s1): where the path drops connections idle for less than the ping interval (300 s by default), set an interval below that idle timeout, so that pings keep the channel in use. The controller reads it only at start: a JVM option and a restart, not a Script Console line.

  ```bash
  systemctl cat jenkins | grep -n JAVA_OPTS   # the options in force now
  sudo systemctl edit jenkins   # in the drop-in, under [Service], repeat those options and add one:
  #   Environment="JAVA_OPTS=<CURRENT_OPTIONS> -Dhudson.slaves.ChannelPinger.pingIntervalSeconds=<SECONDS>"
  #   <SECONDS>: below the path's idle timeout; a value under 1 turns the ping off.
  # The restart aborts running builds (see <JENKINS_URL>/computer/; <JENKINS_URL>/quietDown stops new ones so
  # that these can finish). The Jenkins administrator decides.
  sudo systemctl restart jenkins
  ```

  **Verification:** `println System.getProperty("hudson.slaves.ChannelPinger.pingIntervalSeconds")` in the Script Console prints the value; Step 1 shows no new `Ping failed` line for that agent. Undo: remove the option and restart.

### Cause B: Controller JVM heap exhausted (OutOfMemoryError)

**Statement:** The controller heap is too small for the live data set or for transient spikes (large test-report parsing, many concurrent builds), so the JVM throws OutOfMemoryError and stalls or kills builds and agent channels.
**Chain:**
- root: controller `-Xmx` heap is smaller than the working set / transient peak
- s1: old generation fills and the GC spends most CPU reclaiming nothing
- s2: JVM throws `OutOfMemoryError`; threads (including agent channels) die or hang
- D: builds fail, hang, or agents disconnect with OOM in the log

**Indicators:**
- root: [Step 3] `jstat` shows old-gen `O` pinned ~100% and `FGC` climbing each second
- s1: [Step 3] `GC.heap_info` shows `used` ≈ `capacity` (no headroom)
- s2: [Step 1] controller log shows `java.lang.OutOfMemoryError: Java heap space` or `GC overhead limit exceeded`

**Interventions:**
- **remediation** (root): raise the heap and switch to G1GC (flags of the Jenkins project's GC tuning blog post), and have the JVM write a heap dump if it recurs. The dump directory must exist and be writable by Jenkins; a dump is as large as the heap and holds its contents, credentials included.

  ```bash
  # Linux packages (systemd; jenkins.xml on Windows): the unit no longer reads /etc/sysconfig/jenkins.
  systemctl cat jenkins | grep -n JAVA_OPTS     # the options in force now, -Xmx included
  sudo systemctl edit jenkins                   # in the drop-in, under [Service], keep those options and add:
  #   Environment="JAVA_OPTS=-Djava.awt.headless=true -Xms<SIZE> -Xmx<SIZE> -XX:+UseG1GC -XX:+AlwaysPreTouch
  #     -XX:+UseStringDeduplication -XX:+HeapDumpOnOutOfMemoryError -XX:HeapDumpPath=/var/lib/jenkins/dumps"  (one line)
  #   <SIZE>: above the current -Xmx and within the host's free memory; a smaller value lowers the heap.
  sudo systemctl restart jenkins                # aborts running builds: what it hits and who decides, see the mitigation
  ```

  **Verification:** after restart re-run Step 3 — under load old-gen `O` stays below ~80% and `FGC` is occasional, not continuous; no new OOM in Step 1.
- **mitigation** (s2): restart the controller to clear the wedged heap and unblock the queue while the new heap config is staged. First see what it hits: running builds per node at `<JENKINS_URL>/computer/` and the queue (Step 5). The Jenkins administrator and the owners of those builds decide; where the UI still answers, `<JENKINS_URL>/safeRestart` lets running builds finish first.

  ```bash
  sudo systemctl restart jenkins
  ```

  **Risk:** aborts in-flight builds (a Pipeline build resumes only as far as its durability setting saved its state) and briefly disconnects all agents. **Duration:** until the next heap-pressure spike (minutes-to-hours). **Verification:** the build queue drains and Step 3 shows fresh, low heap usage.

### Cause C: Workspace / temp filesystem full on the agent

**Statement:** The agent's remote-root (workspace) or `/tmp` filesystem fills with stale workspaces, cached tools, and build artifacts, so writes fail and the node is marked unavailable for scheduling.
**Chain:**
- root: workspace/tmp filesystem on the agent reaches 100% (stale workspaces + caches accumulate)
- s1: build steps fail to write or Jenkins flags the node below its free-temp-space threshold
- s2: the node stops accepting work / the running build aborts
- D: build fails with `No space left on device` or sits unscheduled

**Indicators:**
- root: [Step 4] `df -h` shows the workspace or `/tmp` filesystem at `100%` Use
- s1: [Symptom] build console shows `No space left on device` (Java IOException or `Errno 28`)
- s2: [Step 5] queue `why` shows `‘<node>’ is offline`; the node's page gives the cause `Disk space is below threshold of ...`

**Interventions:**
- **remediation** (root): reclaim space and prevent regrowth — enable the Workspace Cleanup plugin (`cleanWs()` post-build) or a discard policy so workspaces and old artifacts do not accumulate.

  ```groovy
  // Declarative pipeline — purge the workspace after every build
  post { always { cleanWs() } }
  // Build retention (options { buildDiscarder(logRotator(numToKeepStr: '<N>')) }) frees the CONTROLLER's JENKINS_HOME,
  // not this agent's workspace, and permanently deletes older builds' logs and artifacts: the job's owner sets <N>.
  ```

  **Verification:** re-run Step 4 — workspace/`/tmp` Use% drops well below 90% and stays there across several builds.
- **mitigation** (s1): manually free space now to unblock scheduling.

  ```bash
  # On the agent host, only while NO build runs on this node (<JENKINS_URL>/computer/<AGENTNAME>/ shows
  # idle executors; mark the node temporarily offline so none starts). 1) List what would go:
  ls -d /var/lib/jenkins/workspace/*@tmp /var/lib/jenkins/workspace/*@2
  find /tmp -maxdepth 1 -name 'jenkins*' -mtime +1 -print
  # 2) Delete that same selection, only if every entry is a leftover: <job>@2 is the workspace of a
  #    concurrent build of <job>, <job>@tmp holds a running step's files.
  rm -rf /var/lib/jenkins/workspace/*@tmp /var/lib/jenkins/workspace/*@2
  find /tmp -maxdepth 1 -name 'jenkins*' -mtime +1 -exec rm -rf {} +
  df -h /var/lib/jenkins/workspace /tmp
  ```

  **Risk:** the deletion is permanent. Removing the workspace or `@tmp` directory of a running build breaks that build, so it is done only on an idle node and only after the owner of the agent and of the listed jobs agrees; without that agreement, or if the listing shows anything unexpected, delete nothing. **Duration:** until workspaces refill. **Verification:** Step 4 shows free space restored; Step 5 shows the node back online.

### Cause D: Plugin/core version mismatch after an upgrade

**Statement:** A plugin (or the core) was upgraded such that an installed plugin's required dependency or minimum Jenkins version is no longer satisfied, so the plugin fails to load and breaks the jobs/build steps that depend on it.
**Chain:**
- root: an upgraded plugin requires a newer dependency or core version than is installed
- s1: Jenkins disables the plugin at startup (unsatisfied dependency)
- s2: pipeline steps/SCM/agent providers from that plugin are missing
- D: builds fail to start or error on the missing step

**Indicators:**
- root: [Step 6] failed-plugins list prints `Update required: <plugin> (...) to be updated to <version> or higher`, `Plugin is missing: ...` or `Jenkins (X) or higher required`
- s1: [Symptom] startup banner shows `Some plugins could not be loaded due to unsatisfied dependencies`
- s2: [Step 6] the script lists the plugin as `INACTIVE`, or its `FAILED` cause reads `Failed to load: <plugin> (<name> <version>)`

**Interventions:**
- **remediation** (root): install the missing/updated dependency or upgrade core to the version the plugin requires, then restart. The restart aborts running builds: check `<JENKINS_URL>/computer/` first, the Jenkins administrator decides; `<JENKINS_URL>/safeRestart` lets them finish.

  ```bash
  # Install the missing or newer dependency in Manage Jenkins > Plugins, then restart.
  # Not with jenkins-plugin-cli on a live controller: by default it writes to /usr/share/jenkins/ref/plugins,
  # not $JENKINS_HOME/plugins, and it first DELETES the directory it is pointed at (never point it at $JENKINS_HOME/plugins).
  sudo systemctl restart jenkins
  ```

  **Verification:** re-run Step 6 — no `INACTIVE`/`FAILED` plugins and the dependency banner is gone; the affected build step resolves.
- **mitigation** (s1): roll the offending plugin back to the last-known-good `.jpi` to restore service. The restart aborts running builds: check `<JENKINS_URL>/computer/` first; the Jenkins administrator decides.

  ```bash
  # Downgrade in Manage Jenkins > Plugins > Installed (per-plugin "Downgrade"),
  # or remove the pinned .jpi and restore the prior version:
  mv "$JENKINS_HOME/plugins/<plugin>.jpi" "$JENKINS_HOME/plugins/<plugin>.jpi.bak"
  cp /backup/plugins/<plugin>.jpi "$JENKINS_HOME/plugins/<plugin>.jpi"
  chown jenkins: "$JENKINS_HOME/plugins/<plugin>.jpi"   # the user Jenkins runs as
  sudo systemctl restart jenkins
  ```

  **Risk:** the rolled-back version may lack a needed fix or re-introduce its own incompatibility. **Duration:** until a compatible upgrade is planned. **Verification:** Step 6 shows the plugin active again and builds run.

### Cause Z: Unidentified

**Statement:** Diagnostics do not match any known root cause above; capture a full diagnostic snapshot and escalate.
**Indicators:**
- [Default]

**Interventions:**
- **mitigation** (D): collect a Support Core support bundle plus a controller thread dump and recent logs, then escalate to the Jenkins administrator/SME.

  ```bash
  # Thread dump (UI):  <JENKINS_URL>/threadDump   |  Support bundle:  Manage Jenkins > Support
  JPID=$(systemctl show -p MainPID --value jenkins)   # without systemd: pgrep -f 'jenkins\.war', and check it prints ONE pid
  umask 077   # the files are readable by you only
  sudo -u jenkins jstack "$JPID" > /tmp/jenkins-threaddump-$(date +%s).txt
  journalctl -u jenkins --since "2 hours ago" --no-pager > /tmp/jenkins-recent.log
  df -h "$JENKINS_HOME" /tmp >> /tmp/jenkins-recent.log
  ```

  **Risk:** low: a thread dump pauses the JVM briefly, and a support bundle, dump or log can hold secrets: read them before attaching. **Duration:** n/a. **Verification:** support bundle, thread dump, and logs attached to the escalation ticket.

## Prevention

- Set the controller heap explicitly (`-Xmx` = `-Xms`) with G1GC and `-XX:+HeapDumpOnOutOfMemoryError`; size heap to live data plus headroom for test-report spikes. Alert on JVM old-gen > 80% and full-GC rate.
- Monitor `df` on every agent's remote root and `/tmp`; alert at 85% and auto-clean workspaces via `cleanWs()` and `logRotator` build retention. Keep agent free temp space above the node's configured threshold.
- Use agent labels (do not tie jobs to a single named agent) and provision enough executors so one offline node cannot starve the queue; alert on queue wait time and on `<node> is offline`.
- Keep agent hosts awake (disable sleep/power-saving), and keep the `ChannelPinger` interval and TCP keepalives below the idle timeout of any firewall/NAT on the path.
- Stage plugin/core upgrades on a test controller; read each plugin's required-core and dependency versions before upgrading, and keep prior `.jpi` files for fast rollback.

## Sources

- [Obtaining a thread dump](https://www.jenkins.io/doc/book/troubleshooting/obtaining-a-thread-dump/) — `/threadDump`, and `jstack` run as the user Jenkins runs as (Cause Z).
- [Viewing logs](https://www.jenkins.io/doc/book/system-administration/viewing-logs/) — `journalctl -u jenkins.service` and `JENKINS_LOG` (Step 1).
- [Executor starvation](https://www.jenkins.io/doc/book/using/executor-starvation/) — why a build waits in the queue: agent offline, executor busy, label busy (Step 5, Cause C).
- [Monitoring: ping thread](https://www.jenkins.io/doc/book/system-administration/monitoring/) — what the ping between controller and agent does, and when it closes the channel (Cause A).
- [System properties](https://www.jenkins.io/doc/book/managing/system-properties/) — `hudson.slaves.ChannelPinger.pingIntervalSeconds`, default 300 (Cause A).
- [ChannelPinger.java](https://github.com/jenkinsci/jenkins/blob/master/core/src/main/java/hudson/slaves/ChannelPinger.java) — `Ping failed. Terminating the channel`, and the property read at start (Cause A).
- [Systemd services](https://www.jenkins.io/doc/book/system-administration/systemd-services/) — `systemctl edit jenkins` and `JAVA_OPTS` in the drop-in unit (Causes A and B).
- [Plugin Installation Manager Tool](https://github.com/jenkinsci/plugin-installation-manager-tool) — what `jenkins-plugin-cli` does to its plugin directory (Cause D).
- [Pipeline syntax](https://www.jenkins.io/doc/book/pipeline/syntax/) — `post`, `options`, `buildDiscarder` (Cause C).
- [GC tuning](https://www.jenkins.io/blog/2016/11/21/gc-tuning/) — the G1GC flags of Cause B (a blog post of the Jenkins project, not reference documentation).
