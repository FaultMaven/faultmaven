---
id: "python-memory-growth"
title: "Python process memory growth (leaks, reference cycles, unbounded caches)"
domain: application
service: python
symptom_class: [oom]
severity: high
scope: global
version: "1.1.0"
last_updated: "2027-01-01"
verified_by: "claude-fable-5-2 (AI review against vendor documentation; commands not executed)"
verification_method: documentation-review
verified_on: "2027-01-01"
status: verified
tags: [oom, memory-leak, tracemalloc, reference-cycle, copy-on-write]
difficulty: advanced
---

## Symptom Recognition

- Process RSS climbs monotonically over hours/days and never plateaus; `RES` in `top`/`htop` only grows.
- Linux OOM killer kills the process: `dmesg` shows `Out of memory: Killed process <pid> (<comm>)` (the host ran out) or `Memory cgroup out of memory: Killed process <pid> (<comm>)` (a container or unit limit was reached; kernel 4.18 prints the prefix on a `Kill process` line and a bare `Killed process` line after it), often after an `oom-kill:constraint=...` line; `<comm>` is the process name (`python3`, `gunicorn`, ...).
- Containerized: the container's last state shows reason `OOMKilled` with exit code 137 (137 alone is `128 + 9`, any SIGKILL, not proof of an OOM kill); cgroup v2 `memory.current` rises toward `memory.max` (cgroup v1: `memory.usage_in_bytes` toward `memory.limit_in_bytes`).
- Application raises `MemoryError`, or allocation latency spikes as the allocator thrashes.
- After a `fork()` (e.g. Gunicorn/uWSGI prefork, `multiprocessing`), total memory of all workers grows far faster than expected.

## Applicability

- CPython 3.7+ (`gc.freeze()` requires 3.7+; `tracemalloc` requires 3.4+). Examples assume 3.11+.
- Access: a test environment in which one unit of the application's work can be run in a fresh interpreter. Steps 2 to 4 start a new process and really do that work (writes and outgoing calls included); they do not look into the running one. For the live process: `ps`, `pmap`, and `py-spy` (stacks only).
- Tools: `tracemalloc` and `gc` (stdlib); `objgraph` (`pip install objgraph`; its `show_backrefs(..., filename='x.png')` needs Graphviz's `dot` on `PATH`, and without it only the `.dot` file is written); `cachetools` (`pip install cachetools`) for the Cause A example; `py-spy` (`pip install py-spy`; attaching to a running pid needs root or `SYS_PTRACE`); OS tools `top`/`htop`, `ps`, `dmesg`, `pmap`.

## Diagnostic Steps

### Step 1: Read the OS-level totals and confirm the growth and any OOM kill

```bash
# Watch RSS over time for the target pid
ps -o pid,rss,vsz,cmd -p "$PID"
# Per-mapping breakdown, largest resident first: anonymous memory ("[ anon ]", the heap) against file-backed mappings
pmap -x "$PID" | sort -k3 -n -r | head -20
# Confirm an OOM kill happened, if any
dmesg -T | grep -iE "oom|killed process" | tail -5
```

Expected output: `RSS` (KiB) rising across repeated runs; `pmap` shows the growth in anonymous mappings (`[ anon ]`). Python's object arenas, Python's larger blocks and a native library's `malloc` memory are all anonymous, so this step shows that memory grows, not whose it is: Step 2 (traced memory against RSS) separates Python from native.

### Step 2: Diff two tracemalloc snapshots to find the allocating line

```bash
PYTHONTRACEMALLOC=25 python - <<'PY'
import tracemalloc, gc
from yourapp import run_one_cycle  # replace with one unit of repeated work
def rss_mib():                       # resident memory of this process
    with open('/proc/self/status') as f:
        return next(int(l.split()[1]) for l in f if l.startswith('VmRSS:')) / 1024
tracemalloc.start(25)
run_one_cycle()                      # warm up
snap1 = tracemalloc.take_snapshot()
cur1, rss1 = tracemalloc.get_traced_memory()[0], rss_mib()
for _ in range(100):                 # repeat the suspected leaking work
    run_one_cycle()
gc.collect()
cur2, rss2 = tracemalloc.get_traced_memory()[0], rss_mib()
snap2 = tracemalloc.take_snapshot()
top = snap2.compare_to(snap1, 'lineno')
print("[ Top 10 growth ]")
for stat in top[:10]:
    print(stat)
print(f"growth over the loop: traced={(cur2-cur1)/2**20:.1f} MiB  RSS={rss2-rss1:.1f} MiB")
# Full traceback of the largest allocation site in the second snapshot (largest, not fastest-growing):
for line in snap2.statistics('traceback')[0].traceback.format():
    print(line)
PY
```

Expected output: a ranked list like `app/cache.py:42: size=120 MiB (+118 MiB), count=50000 (+49900), average=2517 B`. A line whose `size`/`count` grows roughly linearly with the loop count is the leak site. On the `growth over the loop` line, traced memory and RSS rising together mean Python allocations; RSS rising over more and more iterations while traced stays flat means memory that no Python allocator handed out. RSS is a rough figure (tracing itself uses memory): raise the loop count before reading it.

### Step 3: Measure the GC and look for reference cycles

```bash
python - <<'PY'
import gc
from yourapp import run_one_cycle
# DEBUG_LEAK = DEBUG_COLLECTABLE|DEBUG_UNCOLLECTABLE|DEBUG_SAVEALL. SAVEALL keeps every unreachable object in
# gc.garbage instead of freeing it: run this in a test process, never in the serving one
gc.set_debug(gc.DEBUG_LEAK)
for _ in range(50):
    run_one_cycle()
print("gen counts:", gc.get_count())
print("unreachable objects found by this pass:", gc.collect())
print("gc.garbage (every unreachable object found, kept by DEBUG_SAVEALL):", len(gc.garbage))
for obj in gc.garbage[:5]:
    print("  ", type(obj), id(obj))
for s in gc.get_stats():
    print(s)
PY
```

Expected output: when the work creates reference cycles, `len(gc.garbage)` grows with the loop count: under `DEBUG_LEAK` it holds every unreachable object any collection found (the automatic ones during the loop included), collectable or not, and `gc.collect()` returns the number found by that last pass. `DEBUG_LEAK` prints `gc: collectable <type 0x...>` on stderr for each cycle member. Truly uncollectable objects are the `uncollectable` counts of `gc.get_stats()`; since Python 3.4 they are normally 0.

### Step 4: Count live objects by type and trace what holds them

```bash
python - <<'PY'
import gc, objgraph
from yourapp import run_one_cycle
run_one_cycle()                         # warm up
objgraph.show_growth(limit=15)          # baseline: the first call prints every type as growth; ignore its output
print("tracked objects before:", len(gc.get_objects()))
for _ in range(100):
    run_one_cycle()
objgraph.show_growth(limit=15)          # types whose count grew since the baseline (it runs gc.collect() itself)
print("tracked objects after:", len(gc.get_objects()))
# Pick the suspect type, find one instance, show what refers to it:
import yourapp
objs = objgraph.by_type('YourLeakyClass')
if objs:
    objgraph.show_backrefs(objs[:1], max_depth=5, filename='/tmp/backrefs.png')
    print("referrers:", [type(r) for r in gc.get_referrers(objs[0])][:10])
PY
```

Expected output: the second `show_growth` lists only the types whose count rose during the loop, e.g. `YourLeakyClass      100      +100` (about one per iteration), and prints nothing when no type grew; `gc.get_referrers` / the backref graph reveals the container (a module-level `dict`/`list`, a registry, or a closure cell) still holding every instance (ignore the `list` named `objs`, which the script itself made). Growth here is of reachable objects: what a full collection can free is already gone. The graph prints short values of the objects it shows, so with real data it can hold secrets or customer data: keep it private and delete it after use.

## Causes

### Cause A: Module-global or class-level container accumulates entries without bound
**Statement:** A long-lived module-global or class-attribute container (a `list`, `dict`, or registry that is never trimmed) keeps appending one entry per request/iteration, so every object created on the hot path stays reachable for the life of the process.
**Chain:**
- root: a process-lifetime container is appended to on every iteration and never evicted
- s1: every per-iteration object remains strongly reachable from that container
- s2: live Python-heap object count and RSS rise linearly with workload
- D: RSS exceeds the cgroup/OS limit and the process is OOM-killed
**Indicators:**
- root: [Step 4] `objgraph.show_growth` shows one type growing linearly and `gc.get_referrers` points at a module-level/class-level `dict`/`list`
- s1: [Step 2] tracemalloc diff blames a single line that appends to that container, with `count` proportional to iterations
- s2: [Step 1] RSS in `ps` rises monotonically across runs with no plateau
- D: [Step 1] `dmesg` shows a `Killed process` line (`Out of memory:` or `Memory cgroup out of memory:`) for the python pid
**Interventions:**
- **remediation** (root): Replace the unbounded container with a bounded cache and explicit eviction; cap size at the working-set, not the lifetime, of the workload.

  ```python
  from functools import lru_cache
  # for a manual dict cache, switch to a bounded structure:
  from cachetools import LRUCache
  CACHE = LRUCache(maxsize=10_000)     # evicts least-recently-used past maxsize; not thread-safe: use a lock
  # for decorated functions:
  @lru_cache(maxsize=1024)             # NOT maxsize=None (unbounded)
  def expensive(key): ...
  ```

  **Verification:** Re-run Step 2; the previously-growing line's `size`/`count` now plateaus instead of scaling with loop count.
- **mitigation** (s1): Periodically clear the container on a size/time threshold until the bounded structure ships.

  ```python
  if len(CACHE) > 50_000:
      CACHE.clear()        # or .cache_clear() for an lru_cache-decorated fn
  ```

  **Risk:** Everything in the container is dropped for good: do this only for a cache whose entries can be rebuilt, never for a registry or queue that holds the only copy. A full clear causes a cold-cache latency spike and can re-fetch hot keys. **Duration:** Hours, until the bounded cache is deployed. **Verification:** as a rule of thumb Step 1 RSS stops climbing and may sawtooth; freed blocks are not always returned to the OS, so a flat RSS after a clear is a pass, and `tracemalloc.get_traced_memory()` falling on each clear is the direct check.

### Cause B: Reference cycle containing an object with a finalizer is collectable but never collected promptly (uncollectable only before Python 3.4)
**Statement:** With the cyclic collector enabled, objects linked in reference cycles (parent↔child back-references, a cycle with a `__del__` object) never reach a zero refcount, so they pile up between generational GC passes faster than the passes free them; a full collection does free them.
**Chain:**
- root: code creates reference cycles among objects the cyclic GC must reclaim
- s1: refcounting alone cannot free the cycle members; they survive until the collector examines the generation they are in (the oldest generation least often)
- s2: cycle members accumulate faster than collection runs, growing the heap. A `__del__` method does not make a cycle uncollectable (PEP 442, Python 3.4); only C extension types with a `tp_del` slot still end in `gc.garbage`
- D: RSS exceeds the limit and the process is OOM-killed
**Indicators:**
- root: [Step 3] under `DEBUG_LEAK`, `len(gc.garbage)` (every unreachable object the collector found) grows with the number of iterations
- s1: [Step 3] `DEBUG_LEAK` prints `gc: collectable <...>` lines for the cycle members each cycle
- s2: [Step 4] `show_growth`, which runs a full collection before it counts, does not list the suspect type, although Step 3 finds its cycles. A type that still grows there is reachable: a container holds it, and breaking cycles or collecting more often will not free it
- D: [Symptom] pod restarts `OOMKilled` (exit 137)
**Interventions:**
- **remediation** (root): Break the cycle at the source — use `weakref.ref`/`weakref.WeakValueDictionary` for back-references, or null out the link in a `try/finally`/context manager so no cycle forms.

  ```python
  import weakref
  class Child:
      def __init__(self, parent):
          self._parent = weakref.ref(parent)   # not a strong back-reference
  ```

  **Verification:** Re-run Step 3; `len(gc.garbage)` no longer grows with the loop count.
- **defensive_fix** (s1): Force a full collection at a safe checkpoint to reclaim cycles before they pile up.

  ```python
  import gc
  gc.collect()   # full collection across all generations at end of each request batch
  ```

  **Risk:** Each call stops the Python code of that process for a time that grows with the number of tracked objects: call it between batches, not in every request. **Verification:** Step 1 RSS plateaus or sawtooths at the checkpoint cadence rather than climbing continuously.

### Cause C: A C-extension / native allocation leaks memory invisible to the Python GC
**Statement:** A C extension or `ctypes`/`cffi` binding (or a native library such as an image, crypto, or BLAS backend) allocates off the Python heap and fails to free it, so RSS grows even though Python-object counts and tracemalloc totals stay flat.
**Chain:**
- root: a native/C-extension code path allocates memory with its own `malloc` and never frees it (a missing `free` or release call)
- s1: the bytes live outside the Python heap, so `gc` and `tracemalloc` do not see or reclaim them
- s2: process RSS rises while Python-tracked memory stays flat
- D: RSS exceeds the limit and the process is OOM-killed
**Indicators:**
- root: [Step 1] `pmap -x` shows the growth in anonymous mappings (`[ anon ]`); Python's own memory is there too, so this alone does not separate native from Python (s1 does), and leaked `malloc` memory is not listed under the library's file name
- s1: [Step 2] traced growth stays roughly flat while RSS growth climbs with the loop count (the gap is native)
- s2: [Step 4] the tracked-object count is flat and the second `show_growth` lists nothing that grows, despite rising RSS
- D: [Symptom] application raises `MemoryError` or the container is `OOMKilled`
**Interventions:**
- **remediation** (root): Upgrade/patch the offending native library to a version with the leak fixed, or fix the binding to release every native handle (call the library's `free`/`close`/`del` in a `finally`).

  ```bash
  # takes the NEWEST release (and may move its dependencies): where versions are pinned, change the pin
  # to the release with the leak fix and rebuild instead
  pip install --upgrade <leaky-package>
  # see which native libs are mapped
  pmap -x "$PID" | grep -iE '\.so'
  ```

  **Risk:** The running process keeps the old library until it is restarted; the service's owner decides that restart (it drops the requests in flight and the in-memory state). Undo by installing the previous version. **Verification:** Re-run Step 2; RSS no longer grows while traced memory is flat.
- **mitigation** (s1): Recycle workers after a bounded number of requests so native leaks are reclaimed by process exit.

  ```bash
  pgrep -af gunicorn     # read-only: the master and workers the change applies to, and the flags they run with now
  # add the two flags to the command line it already has; the numbers are examples
  gunicorn app:app <its-present-flags> --max-requests 1000 --max-requests-jitter 100
  ```

  **Risk:** The flags take effect at a restart of the master, which drops requests in flight; the service's owner decides and schedules it. Afterwards each worker restart loses that worker's in-memory state and adds brief latency. **Duration:** Until the native leak is patched. **Verification:** Step 1 RSS sawtooths at the `--max-requests` cadence instead of climbing without bound.

### Cause D: Cyclic GC disabled before fork is never re-enabled in workers, so cyclic garbage accumulates in every worker
**Statement:** `gc.disable()`, called in the parent before `fork()` to keep copy-on-write pages shared, is inherited by the workers and never undone with `gc.enable()`, so no automatic collection ever runs in a worker and every worker's private memory fills with cyclic garbage.
**Chain:**
- root: the parent calls `gc.disable()` before the fork and no worker calls `gc.enable()`
- s1: workers never run an automatic cyclic collection, so cycles created after the fork accumulate in each worker's private memory
- s2: each worker's private RSS grows and total prefork memory balloons
- D: workers are OOM-killed one after another
**Indicators:**
- root: [Step 3] inside a worker, `gc.isenabled()` is `False` and the `collections` counts of `gc.get_stats()` do not advance. Have the application log both from a worker: Step 3 as written starts a new interpreter, whose collector is on
- s1: [Step 4] also logged from inside a worker, `len(gc.get_objects())` grows continuously and a forced `gc.collect()` returns a large count (it pauses that worker while it runs)
- s2: [Step 1] each forked worker's RSS climbs in parallel; `pmap -X "$PID"` (the fields of `/proc/PID/smaps`) shows `Private_Dirty` growing (`pmap -x` has no shared/private split)
- D: [Step 1] a kernel `Killed process` line per worker pid; Gunicorn's master logs `Worker (pid:<n>) was sent SIGKILL! Perhaps out of memory?`
**Interventions:**
- **remediation** (root): Use the documented CoW-friendly sequence — `gc.disable()` early in the parent, `gc.freeze()` right before fork, and `gc.enable()` early in each child.

  ```python
  import gc, os
  gc.disable()
  # ... build long-lived parent state ...
  gc.freeze()                 # move parent objects to the permanent generation
  pid = os.fork()
  if pid == 0:                # child
      gc.enable()             # re-enable cyclic collection in the worker
      # ... serve requests ...
  # Gunicorn with preload_app: gc.disable() in the config file, gc.freeze() in the pre_fork hook, gc.enable() in post_fork
  ```

  Re-enabling the collector need not cost the page sharing: a collection in a child un-shares a page by writing the `gc_refs` of the parent's objects, and `gc.freeze()` keeps those objects out of every later collection.

  **Risk:** A code change that takes effect when the parent process is restarted; the service's owner schedules it (requests in flight and in-memory state are lost). **Verification:** the workers' own log shows `gc.isenabled()` `True` and `collections` counts that advance, and Step 1 worker RSS plateaus.

### Cause Z: Unidentified
**Statement:** Memory growth is confirmed but none of the above roots match the collected evidence; the leak source is not yet localized.
**Indicators:**
- [Default]
**Interventions:**
- **mitigation** (D): Capture a full diagnostic snapshot and escalate to the SME.

  ```bash
  ps -o pid,rss,vsz,cmd -p "$PID" > /tmp/mem_ps.txt
  pmap -x "$PID" > /tmp/mem_pmap.txt
  grep -E 'VmRSS|RssAnon|RssFile|RssShmem' "/proc/$PID/status" > /tmp/mem_status.txt
  # call stacks only; needs root or SYS_PTRACE (Kubernetes drops it by default) and pauses the process while it reads
  py-spy dump --pid "$PID" > /tmp/mem_pyspy.txt
  dmesg -T | grep -iE "oom|killed process" | tail -20 > /tmp/mem_dmesg.txt
  ```

  **Risk:** Diagnostic snapshot only; does not stop the growth. `py-spy dump` pauses the target for the moment it reads the stacks and fails with `Permission Denied` without root or `SYS_PTRACE`: that refusal is not a symptom, and this runbook gives no command that adds the capability (the owner of the workload's security policy decides). Command lines can hold secrets: read the files before sharing them. The target's `gc` counters can be read only by code inside it (log `gc.isenabled()`, `gc.get_count()` and `gc.get_stats()` from the application); a new `python` process reports its own. **Duration:** Single capture. If OOM is imminent the owner of the service (or its on-call) decides whether to recycle the process, after `ps -o pid,user,lstart,cmd -p "$PID"` shows it is the one meant: a restart drops the requests in flight and the in-memory state, and for a leak only resets the clock. **Verification:** Snapshot files exist and are attached to the escalation ticket for SME review.

## Prevention

- Bound every cache: `functools.lru_cache(maxsize=N)` (never `maxsize=None` on hot paths), or `cachetools.LRUCache`/`TTLCache`; never use a bare module-global `dict`/`list` as a lifetime cache.
- Use `weakref`/`WeakValueDictionary` for registries and parent↔child back-references to avoid reference cycles.
- Add a memory regression test: assert tracemalloc `get_traced_memory()` does not grow after N iterations of the hot path.
- Alert on RSS slope, not just absolute RSS: page when RSS rises monotonically for >30 min with no plateau, and alert on containers last terminated with reason `OOMKilled` (exit code 137 alone is any SIGKILL).
- Give the container a memory limit through its orchestrator (Kubernetes `resources.limits.memory`, `docker run --memory`; in the kernel it is `memory.max` on cgroup v2 and `memory.limit_in_bytes` on v1, and a value written there by hand does not last) so a leak is killed inside its own cgroup rather than thrashing the host. Read the current limit and the steady working set first and set above them: at a limit below current usage the OOM killer is invoked at once. `resource.RLIMIT_AS` is not a substitute: it caps the address space, not RSS, so a value near the expected RSS makes `mmap`/`brk` fail (`MemoryError`) in a healthy process.
- For prefork servers, set `--max-requests`/`--max-requests-jitter` (Gunicorn) or equivalent as a safety net, and follow the `gc.disable()`→`gc.freeze()`→`gc.enable()` fork sequence.
- Keep native dependencies patched; subscribe to security/leak advisories for crypto, image, and BLAS backends.

## Sources

- [objgraph source](https://github.com/mgedmin/objgraph/blob/master/objgraph.py) — `show_growth` (the increase since the previous call), `by_type`, `show_backrefs`.
- [py-spy README](https://github.com/benfred/py-spy/blob/master/README.md) — `dump --pid`, the permissions it needs, `--nonblocking`.
- [Gunicorn settings](https://github.com/benoitc/gunicorn/blob/master/docs/content/reference/settings.md) — `max_requests`, `max_requests_jitter`, `preload_app`, `pre_fork`, `post_fork`.
- [functools](https://docs.python.org/3/library/functools.html) — `lru_cache(maxsize=...)`, `cache_clear()`.
- [Tracemalloc](https://docs.python.org/3/library/tracemalloc.html) — `tracemalloc.start(nframes)`, `take_snapshot()`, `Snapshot.compare_to(old, 'lineno')`, `statistics('traceback')`, `get_traced_memory()`, and the two-snapshot diff / "Top 10" display example used in Step 2.
- [Gc](https://docs.python.org/3/library/gc.html) — `gc.set_debug(gc.DEBUG_LEAK)` (= `DEBUG_COLLECTABLE|DEBUG_UNCOLLECTABLE|DEBUG_SAVEALL`), `gc.garbage` and what `DEBUG_SAVEALL` puts in it, `gc.collect()`, `gc.get_objects()`, `gc.get_referrers()`, `gc.get_count()`, `gc.get_stats()`, and the `gc.disable()`→`gc.freeze()`→`gc.enable()` copy-on-write-friendly fork sequence (Cause D, Step 3).
