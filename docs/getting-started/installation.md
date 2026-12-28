# FaultMaven Installation Guide

Complete guide for installing and configuring FaultMaven.

**Note**: This guide covers installing **FaultMaven Standalone** — the self-hosted, single-user, fair-source (FSL-1.1-ALv2) deployment you run on your own hardware with fixed simple defaults. **Cloud** is the separate cloud-native deployment (multi-tenant; run as FaultMaven-hosted SaaS or self-hosted as a private cloud), configured through Kubernetes rather than installed via this guide — see [Scaling Beyond Standalone (Cloud)](#scaling-beyond-standalone-cloud). Standalone and Cloud are the same core engine, differing only by configuration and which composed modules are present.

## Table of Contents

- [Deployment Profiles](#deployment-profiles)
- [Standalone (Default)](#standalone-default)
- [Scaling Beyond Standalone (Cloud)](#scaling-beyond-standalone-cloud)
- [Configuration](#configuration)
- [Troubleshooting](#troubleshooting)

---

## Deployment Profiles

FaultMaven is **one codebase**. Standalone and Cloud run the same code and schema, differing only by **configuration** and by **which composed modules are present**. You choose the deployment at install time:

- **Standalone** — self-hosted, **single-user**, with **fixed simple defaults** (SQLite, in-process FakeRedis, embedded ChromaDB, local filesystem). No scale-backend knobs are surfaced; setup is "pick an LLM provider, paste a key, go." **This guide covers Standalone.**
- **Cloud** — the cloud-native deployment architecture (multi-tenant, elastic), run as managed SaaS *or* self-hosted as a private cloud. Its production infrastructure (PostgreSQL, Redis, object storage, observability, PII redaction) is configured through **Kubernetes ConfigMaps/Secrets**. See [Scaling Beyond Standalone (Cloud)](#scaling-beyond-standalone-cloud).

| | Standalone | Cloud |
|---|---|---|
| **Operator** | Self-hosted | FaultMaven-hosted, or self-hosted private cloud |
| **Tenancy / users** | Single-tenant, single-user | Multi-tenant, multi-user |
| **Database** | SQLite (fixed) | PostgreSQL |
| **Sessions** | In-process FakeRedis (fixed) | Redis |
| **File storage** | Local filesystem (fixed) | Object storage (S3) |
| **Observability / PII** | Basic logging | Opik tracing, Prometheus, Presidio PII redaction |
| **Configuration surface** | Single slim `.env` | Kubernetes ConfigMaps + Secrets |

---

## Standalone (Default)

### Quick Start

Perfect for local development, testing, and single-operator self-hosting. Zero external dependencies required.

```bash
# Clone the repository
git clone https://github.com/FaultMaven/faultmaven.git
cd faultmaven

# Configure your LLM provider
cp .env.example .env
# The ONLY required setting: one provider's API key (set CHAT_PROVIDER + its
# *_API_KEY, or CHAT_PROVIDER=local for Ollama). Everything else has a default;
# the auth secret is auto-generated on first run.

# Start with Docker (recommended)
./faultmaven.sh start
```

On first start the API auto-initializes the database, runs migrations, creates a default admin, and seeds the bundled Knowledge Base. To run as a local process instead of Docker, see [Running the Server](#running-the-server).

> **Where the images come from:** `./faultmaven.sh start` pulls pre-built images
> from the GitHub Container Registry — `ghcr.io/faultmaven/faultmaven` and
> `ghcr.io/faultmaven/faultmaven-dashboard`. Tags default to `latest` (auto-refreshed
> on each start) and are pinnable via `FM_IMAGE_TAG` / `FM_DASHBOARD_IMAGE_TAG` in
> `.env`. To build from your local source instead, use `./faultmaven.sh start --build`
> (API) and `--build-dashboard` (Dashboard, from a sibling `../faultmaven-dashboard`).
> To see which build is running, use `./faultmaven.sh version`.

### What's Included

The standalone default includes all core features:

- ✅ **FastAPI REST API server**
- ✅ **Multi-LLM support** (9 providers: Anthropic, OpenAI, Gemini, Fireworks, Groq, HuggingFace, Cohere, OpenRouter, Local Ollama/vLLM)
- ✅ **Agentic framework** with autonomous reasoning
- ✅ **Knowledge base** (ChromaDB with RAG)
- ✅ **SQLite database** (local file storage)
- ✅ **In-memory sessions** (no external cache needed)
- ✅ **Local file storage** (no cloud dependencies)
- ✅ **All API endpoints** (full REST API)
- ✅ **JWT authentication**
- ✅ **Case management**
- ✅ **Evidence processing**

### Configuration

Create a `.env` file in your project directory:

```bash
# Minimal configuration for standalone
CHAT_PROVIDER=gemini
GEMINI_API_KEY=your_gemini_api_key_here

# Optional: Use OpenAI instead
# CHAT_PROVIDER=openai
# OPENAI_API_KEY=your_openai_api_key_here

# Optional: Use Anthropic instead
# CHAT_PROVIDER=anthropic
# ANTHROPIC_API_KEY=your_anthropic_api_key_here
```

### Default Behavior

Standalone uses the following defaults:

```python
# Storage (no external dependencies)
database_url = "sqlite+aiosqlite:///./data/faultmaven.db"  # cases, users and every other table
# Sessions: FakeRedis (in-process, no external server needed)
# Vectors: ChromaDB PersistentClient (local, no external server needed)
vector_storage_type = "chromadb"

# Production features (disabled by default)
opik_enabled = False
tracing_enabled = False
# Metrics: off by default (see below)
protection_enabled = False
sanitize_pii = False
```

`METRICS_EXPORTER=prometheus_http` serves `/metrics`. The environment variable `ENABLE_METRICS=true` makes every first-party collector record; each is created through the metrics shim. Both variables are off by default.

### Running the Server

```bash
# Docker (recommended)
./faultmaven.sh start

# Or as a local process (development)
# torch's CPU build first: the knowledge-base search worker's memory limit is set for it
pip install torch --index-url https://download.pytorch.org/whl/cpu
pip install -e ".[dev]"
./scripts/faultmaven-dev.sh start

# Or run the server directly (what the Docker image runs)
HOST=0.0.0.0 PORT=8090 RELOAD=false python -m faultmaven.server
```

`python -m faultmaven.server` reads host, port and reload from settings, so set
`HOST`, `PORT` and `RELOAD` as above. With none of them set and no LLM
provider configured (no API key for any of the nine providers, and no
`LOCAL_LLM_URL` for a local Ollama/vLLM server, in the environment or in the
`.env` of the working directory), the zero-config `local` preset
applies and it serves `127.0.0.1:8000` with the reloader on. Configuring any one
provider, Redis (`REDIS_HOST`), ChromaDB (`CHROMADB_URL`), or naming an
`ENVIRONMENT` other than `development` declines the preset.

### API Access

Once running, access the API at:

- **API Base URL**: `http://localhost:8090`
- **API Documentation**: `http://localhost:8090/docs` (Swagger UI)
- **Health Check**: `http://localhost:8090/health`

---

## Scaling Beyond Standalone (Cloud)

Standalone runs on **fixed simple defaults** (SQLite, in-process FakeRedis, embedded ChromaDB, local filesystem) and is **single-user**. Production-grade, multi-tenant infrastructure (PostgreSQL, Redis, object storage) is provided by the **Cloud** deployment architecture.

Cloud is cloud-native: the same core engine plus the composed proprietary modules (billing, usage metering, hosted IAM/admin), configured through **Kubernetes ConfigMaps and Secrets** (not a `.env` file) and operated either as FaultMaven-hosted SaaS or self-hosted as a private cloud. The data-tier wiring (PostgreSQL, Redis, S3), observability (Opik, Prometheus), and PII redaction (Presidio) live in the cloud config surface.

- **Managed SaaS:** [app.faultmaven.ai](https://app.faultmaven.ai/) — no installation required. Cloud beta is open: sign up with your email, free while it is in beta.
- **Self-hosted Cloud (private cloud):** see the Kubernetes manifests and Helm charts in the **faultmaven-enterprise-infra** repository. Its PostgreSQL must not let `PUBLIC` create in schema `public` — the default on a cluster initialised by PostgreSQL 14 or earlier; [Database Migrations](../guides/database-migrations.md#postgresql-no-one-but-the-schemas-owner-creates-in-public) says how to check and the one command that fixes it.

The settings that back this infrastructure still exist in the codebase (see [Configuration](#configuration)); they are simply **not part of the Standalone `.env` surface** and are supplied by the cloud config contract.

---

## Configuration

### Environment Variables Reference

#### Core Settings

| Variable | Default | Description |
|----------|---------|-------------|
| `CHAT_PROVIDER` | `gemini` | LLM provider: `gemini`, `openai`, `anthropic`, `fireworks`, `groq`, … (required: must be set explicitly with its API key) |
| `FIREWORKS_API_KEY` | - | Fireworks AI API key |
| `OPENAI_API_KEY` | - | OpenAI API key |
| `ANTHROPIC_API_KEY` | - | Anthropic API key |
| `HOST` | `0.0.0.0` | Server host |
| `PORT` | `8090` | Server port (`8000` under a `CONFIG_PRESET` or the zero-config preset) |
| `WORKERS` | `1` | Server worker processes (`RELOAD=true` serves one and ignores it). More than one needs a Redis server and a ChromaDB server every worker reaches (`REDIS_URL` or `REDIS_HOST`, and `CHROMADB_URL`): startup refuses the in-process FakeRedis and a local ChromaDB, which each worker would hold alone. It also needs PostgreSQL: several workers over a SQLite database are refused, since SQLite is the one-box install. `python -m faultmaven.server` refuses before any worker starts, and runs the startup migrations once before starting them (`WEB_CONCURRENCY` does not change the count) |

#### Database Settings

| Variable | Default | Description |
|----------|---------|-------------|
| `DATABASE_URL` | `sqlite+aiosqlite:///./data/faultmaven.db` | Database connection URL. Cases, users and every other table live here; its dialect (SQLite or PostgreSQL) picks the repository |
| `REDIS_URL` | _(unset)_ | Redis server URL for sessions; wins over `REDIS_HOST` |
| `REDIS_HOST` | _(unset)_ | Redis server host for sessions. With neither variable set, Standalone uses the in-process FakeRedis. A server that is named and cannot be used at startup stops the start |
| `VECTOR_STORAGE_TYPE` | `chromadb` | Vector storage: ChromaDB, a local `PersistentClient` unless `CHROMADB_URL` names a server |

#### Cloud-Surface Settings (configured in Cloud, not the Standalone template)

These settings exist in the codebase but are **not** part of the Standalone `.env` surface — they are supplied by the cloud config contract (Kubernetes ConfigMaps/Secrets). On Standalone they stay at their off defaults.

| Variable | Default | Description |
|----------|---------|-------------|
| `OPIK_ENABLED` | `false` | Enable Opik LLM tracing |
| `TRACING_ENABLED` | `false` | Enable distributed tracing |
| `PROTECTION_ENABLED` | `false` | Does not turn on redaction of what is sent to a model; `true` makes Presidio read [some other texts](../operations/security/pii-sanitization-configuration.md#while-sanitize_pii-is-off) |
| `SANITIZE_PII` | `false` | Redact text sent to a model ([what it needs](../operations/security/pii-sanitization-configuration.md)) |

`ENABLE_METRICS` (default `false`) is not a settings field: the metrics shim reads it from the environment when each collector is created. See [Environment Variables](../development/environment-variables.md#metrics).

#### Redis Configuration (Cloud)

| Variable | Default | Description |
|----------|---------|-------------|
| `REDIS_HOST` | — | Redis host (Cloud; set via ConfigMap/Secret) |
| `REDIS_PORT` | `6379` | Redis port |
| `REDIS_PASSWORD` | — | Redis password (set via Secret) |

#### Security Settings

| Variable | Default | Description |
|----------|---------|-------------|
| `JWT_ALGORITHM` | `RS256` | JWT signing algorithm |
| `JWT_ACCESS_TOKEN_EXPIRY_MINUTES` | `15` | Access token lifetime in **minutes** (1–1440) |
| `JWT_REFRESH_TOKEN_EXPIRY_DAYS` | `7` | Refresh token lifetime in **days**, not minutes (1–90) |

> **These two names apply to both auth modes** — Standalone (local, HS256) and
> Cloud (OAuth, RS256) alike. They are the single source for token lifetimes;
> see `.env.example`. Out-of-range values are rejected at startup rather than
> accepted silently. The earlier `JWT_ACCESS_TOKEN_EXPIRE_MINUTES` /
> `JWT_REFRESH_TOKEN_EXPIRE_DAYS` spelling (**EXPIRE**, not **EXPIRY**) is
> retired: setting either now fails startup with an error naming its
> replacement, so an environment carrying the old name cannot quietly run on
> default lifetimes.

---

## Troubleshooting

### Common Issues

#### Issue: `SQLite database locked`

**Cause**: More than one process is opening the Standalone SQLite database. Standalone is single-user / single-process by design.

**Solution**:
```bash
# Ensure only one FaultMaven instance is running against ./data
ps aux | grep faultmaven
```

> For PostgreSQL, Redis, PII redaction (Presidio), and Opik/Prometheus, see [Scaling Beyond Standalone (Cloud)](#scaling-beyond-standalone-cloud) — these are configured on the Cloud deployment surface.

### Verification Checklist

After installation, verify your setup:

```bash
# 1. Check service status (Docker)
./faultmaven.sh status

# 2. Check the health endpoint
curl http://localhost:8090/health

# 3. Check readiness
curl http://localhost:8090/readiness

# 4. Open the API docs
curl http://localhost:8090/docs
```

> Running as a local process instead of Docker? Use `./scripts/faultmaven-dev.sh health`.

### Getting Help

- **GitHub Issues**: [https://github.com/FaultMaven/faultmaven/issues](https://github.com/FaultMaven/faultmaven/issues)
- **Documentation**: [https://github.com/FaultMaven/faultmaven/blob/main/README.md](https://github.com/FaultMaven/faultmaven/blob/main/README.md)
- **Community**: [Discussions](https://github.com/FaultMaven/faultmaven/discussions)

---

## Additional Resources

- [Architecture Overview](../architecture/architecture-overview.md)
- [API Reference](../reference/api/)
- [Configuration Reference](../reference/configuration/)
- [Quick Start](quickstart.md)
- [Local Development Setup](local-setup.md)
