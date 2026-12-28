# FaultMaven Logging Strategy - Configuration Reference

## Overview

The environment variables that configure logging, tracing and metrics, with an example for each environment. The full list of settings is in [Environment Variables](../../development/environment-variables.md).

## Table of Contents

1. [Core Configuration](#core-configuration)
2. [Infrastructure Logging Patterns](#infrastructure-logging-patterns)
3. [Integration Configuration](#integration-configuration)
4. [Environment-Specific Configurations](#environment-specific-configurations)
5. [Configuration Templates](#configuration-templates)

## Core Configuration

### Basic Logging Settings

| Environment Variable | Default Value | Description | Valid Values |
|---------------------|---------------|-------------|--------------|
| `LOG_LEVEL` | `INFO` | Global log level | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` |
| `LOG_FORMAT` | `json` | Renderer for structured log output | `json`, `console` |
| `ENABLE_METRICS` | `false` | Make shim-created collectors record (see Metrics Export Configuration) | `true`, `false` |

**Example Configuration:**
```bash
export LOG_LEVEL=INFO
export LOG_FORMAT=json
```

## Infrastructure Logging Patterns

### Redis Logging Architecture (2025 Update)

FaultMaven implements a two-tier logging strategy for infrastructure operations based on **internal vs external service classification**:

#### Internal Infrastructure Pattern (Redis Sessions)

**Use Case**: High-frequency internal operations (Redis sessions, internal databases)

**Configuration**:
```bash
# No special environment variables needed - uses lightweight clients by default
# Redis session operations use minimal logging for performance
REDIS_HOST=<redis-host>
REDIS_PORT=<redis-port>
REDIS_PASSWORD=<redis-password>
```

**Characteristics**:
- Uses `create_redis_client()` factory function
- No BaseExternalClient inheritance
- Minimal logging overhead
- Direct Redis operations without comprehensive monitoring
- Only application-level errors are logged

**Example Implementation**:
```python
# ✅ Optimized internal infrastructure pattern
class RedisSessionStore(ISessionStore):
    def __init__(self):
        self.redis_client = create_redis_client()  # Lightweight factory

    async def get(self, key: str):
        # Direct operation - no verbose logging
        return await self.redis_client.get(f"{self.prefix}{key}")
```

#### External Service Pattern (LLM Providers, APIs)

**Use Case**: External service integrations requiring comprehensive monitoring

**Characteristics**:
- Inherits from BaseExternalClient
- Comprehensive logging and monitoring
- Circuit breaker protection
- Retry mechanisms
- Performance tracking
- Health monitoring

**Example Implementation**:
```python
# ✅ Comprehensive external service pattern
class OpenAIClient(BaseExternalClient):
    def __init__(self):
        super().__init__("openai_client", "OpenAI", enable_circuit_breaker=True)

    async def call_api(self, prompt: str):
        # Full monitoring with logging, retries, circuit breakers
        return await self.call_external("completion", self._api_call, prompt)
```

### Migration from Old Pattern

**Before (Anti-pattern)**:
```python
# ❌ Redis session store with excessive logging
class RedisSessionStore(BaseExternalClient):
    async def get(self, session_id):
        return await self.call_external("get_session", self._redis_get, session_id)
# Result: Every HTTP request generated 3-5 log entries for session operations
```

**After (Optimized)**:
```python
# ✅ Lightweight Redis session store
class RedisSessionStore(ISessionStore):
    def __init__(self):
        self.redis_client = create_redis_client()

    async def get(self, session_id):
        return await self.redis_client.get(f"session:{session_id}")
# Result: Zero log entries for normal operations, errors only when needed
```

### Performance Impact

| Metric | Before (BaseExternalClient) | After (Lightweight) | Improvement |
|--------|----------------------------|---------------------|-------------|
| Log entries/second | 600-1000 (session ops) | 0-5 (errors only) | 99%+ reduction |
| CPU overhead | ~15% for logging | <1% for logging | 94% reduction |
| Memory usage | High (log buffering) | Minimal | 90%+ reduction |
| Session op latency | +2-5ms logging | +0.1ms logging | 80%+ faster |

## Integration Configuration

### Opik Tracing Kill Switch

| Environment Variable | Default Value | Description |
|---------------------|---------------|-------------|
| `OPIK_TRACK_DISABLE` | `false` | Suppress all `@opik.track` decorator spans |
| `OPIK_SENTRY_ENABLE` | `false` | The Opik SDK's own crash reporting to Comet's Sentry. Read by the SDK at import; FaultMaven sets `false` unless the environment or `.env` sets it (#2585) |

Spans carry model, provider, usage, timing and their owner tags. They carry no
prompt, response or exception text: a failed call shows only its class, as
`metadata.error_class`. `OPIK_CAPTURE_CONTENT=true` stops the process at
startup until a retention bound for the trace store is verified (#2616 K0),
and `GET /admin/config/status` reports `trace_backend.capture_content`.

Tracing is all-or-nothing. The two variables act at different layers:

- `OPIK_ENABLED` is FaultMaven's own switch, and it is sufficient on its own.
  With it false, `opik_sdk.configure()` configures no backend (URL, project,
  workspace, API key) **and** tracing is actively shut off: every `@opik.track`
  call site re-checks the recorded outcome per call and dispatches straight to
  the undecorated function, and startup additionally flips the SDK's own kill
  switch (`OPIK_TRACK_DISABLE=true` plus `set_tracing_active(False)`). No Opik
  client is constructed, so nothing is sent anywhere.
- `OPIK_TRACK_DISABLE` is read by the **Opik SDK itself**, straight from the
  environment — it is not a `settings.py` field. It is an independent "off"
  switch, and FaultMaven never overrides a value you set: the disabled path
  sets it, and the enabled path restores exactly the value it found (including
  no value at all) before letting the SDK re-derive `is_tracing_active()` from
  the environment. So `OPIK_TRACK_DISABLE=true` suppresses spans even with
  `OPIK_ENABLED=true`. `opik_sdk`, the one module that imports the SDK, loads
  `.env` into the environment first, so a value in `.env` reaches it.

Setting `OPIK_ENABLED=false` is therefore enough to stop tracing completely,
including any outbound request to Comet Cloud (the SDK's default backend when
no URL is configured). This was **not** true before FaultMaven 1121: `OPIK_ENABLED`
then meant only "do not configure a backend", the decorators stayed live, and a
self-hosted deployment with tracing "off" shipped span batches to Comet and got
a stream of `401` rejections. If you are running an older build, set both
variables.

`OPIK_TRACK_DISABLE` remains useful to suppress spans while leaving a backend
configured (`OPIK_ENABLED=true`). Both are read at startup, so a change requires
a restart.

**Examples:**

```bash
# Stop emitting spans but keep the backend configured.
# Honoured even though OPIK_ENABLED is true — FaultMaven does not override it.
OPIK_ENABLED=true
OPIK_TRACK_DISABLE=true

# Turn Opik off entirely — this alone is sufficient
OPIK_ENABLED=false
```

> Per-user, per-session and per-operation trace targeting is **not**
> implemented. Earlier revisions of this page documented `OPIK_TRACK_USERS`,
> `OPIK_TRACK_SESSIONS` and `OPIK_TRACK_OPERATIONS`; no code ever read them and
> the settings fields have been removed. Scope traces by project instead
> (`OPIK_PROJECT_NAME`).

### Metrics Export Configuration

| Environment Variable | Default Value | Description |
|---------------------|---------------|-------------|
| `ENABLE_METRICS` | `false` | Read from the environment when a collector is created |
| `METRICS_EXPORTER` | `none` | Selects exposition: `prometheus_http` or `none` |

`METRICS_EXPORTER=prometheus_http` serves `/metrics`. `ENABLE_METRICS=true` makes every first-party collector record; each is created through the metrics shim.

**Example:**
```bash
export ENABLE_METRICS=true
export METRICS_EXPORTER=prometheus_http
```

## Environment-Specific Configurations

### Development Environment

```bash
LOG_LEVEL=DEBUG
LOG_FORMAT=json
ENABLE_METRICS=false
```

### Staging and Production Environments

```bash
LOG_LEVEL=INFO
LOG_FORMAT=json
ENABLE_METRICS=true
METRICS_EXPORTER=prometheus_http
```

## Configuration Templates

### Docker Compose Configuration

```yaml
# docker-compose.yml
version: '3.8'
services:
  faultmaven:
    environment:
      - LOG_LEVEL=${LOG_LEVEL:-INFO}
      - LOG_FORMAT=json
    logging:
      driver: "json-file"
      options:
        max-size: "10m"
        max-file: "3"
```

### Kubernetes Configuration

```yaml
# kubernetes-config.yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: faultmaven-logging-config
data:
  LOG_LEVEL: "INFO"
  LOG_FORMAT: "json"
  # Opik tracing kill switch
  OPIK_TRACK_DISABLE: "false"
  ENABLE_METRICS: "true"
  METRICS_EXPORTER: "prometheus_http"
```
