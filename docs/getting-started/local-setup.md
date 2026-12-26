# Local Development Setup

This guide covers running FaultMaven components as local processes instead of Docker containers. This is recommended for:

- Contributors developing FaultMaven
- Debugging and troubleshooting
- Environments where Docker isn't available

For the quickest setup, use [Docker Compose](../../README.md#quick-start) instead.

---

## Prerequisites

| Component | Requirement |
|-----------|-------------|
| **API Backend** | Python at the version `pyproject.toml` declares (`requires-python`, 3.11.5 or later) |
| **Dashboard** | Node and pnpm at the versions its `package.json` declares (`engines.node`, `packageManager`) |
| **Copilot** | Node and pnpm at the versions its `package.json` declares (`engines.node`, `packageManager`) |
| **LLM Provider** | API key (OpenAI, Anthropic, etc.) or Ollama |

---

## Component Setup

### 1. Backend API

```bash
# Clone and setup
git clone https://github.com/FaultMaven/faultmaven.git
cd faultmaven

# Create virtual environment
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate

# Install dependencies
# torch's CPU build first: the knowledge-base search worker's memory limit is set for it
pip install torch --index-url https://download.pytorch.org/whl/cpu
pip install -e ".[dev]"

# Configure environment
cp .env.example .env
# Edit .env: Set your LLM API keys (OPENAI_API_KEY, ANTHROPIC_API_KEY, etc.)

# Start the server
./scripts/faultmaven-dev.sh start
# Or: python -m faultmaven.server
```

The API will be available at http://localhost:8090

### 2. Dashboard (Optional)

In a separate terminal:

```bash
# Clone dashboard repository
git clone https://github.com/FaultMaven/faultmaven-dashboard.git
cd faultmaven-dashboard

# Install dependencies (pnpm only: npm cannot resolve the copilot-ui git dependency)
pnpm install

# Configure API endpoint
cp .env.example .env
# The default VITE_API_URL=http://localhost:8090 should work for local development

# Start development server
pnpm dev
```

The Dashboard will be available at http://localhost:3333 (or the next free port Vite prints, when 3333 is taken)

### 3. Copilot Browser Extension (Optional)

In a separate terminal:

```bash
# Clone copilot repository
git clone https://github.com/FaultMaven/faultmaven-copilot.git
cd faultmaven-copilot

# Install dependencies
pnpm install

# Configure environment
cp .env.example .env

# Start development build with hot-reload
pnpm dev          # Chrome
pnpm dev:firefox  # Firefox
```

Load the extension:
- **Chrome:** `chrome://extensions` → Developer mode → Load unpacked → Select `.output/chrome-mv3/`
- **Firefox:** `about:debugging#/runtime/this-firefox` → Load Temporary Add-on → Select file in `.output/firefox-mv3/`

Configure the extension to use your local API: Extension icon → Settings → API URL: `http://localhost:8090`

---

## Development with External Services

For development scenarios requiring persistent storage across restarts, run Redis and ChromaDB separately:

```bash
# Start Redis + ChromaDB
docker run -d --name redis -p 6379:6379 redis:7-alpine
docker run -d --name chromadb -p 8001:8000 chromadb/chroma:latest

# Update .env to use external services
VECTOR_STORAGE_TYPE=chromadb
REDIS_URL=redis://localhost:6379
CHROMADB_URL=http://localhost:8001

# Start the API
./scripts/faultmaven-dev.sh start
```

---

## Verifying Your Setup

After starting the services, run the health check script to verify everything is working:

```bash
# From the faultmaven directory
./scripts/faultmaven-dev.sh health
```

It checks an API this script started (`./scripts/faultmaven-dev.sh start`, which
writes its PID file). For an API started any other way the check exits 1: one
started as your user, such as `python -m faultmaven.server`, is reported as
"Running but unmanaged"; one whose port holder `ss` cannot attribute to a PID,
such as the Docker-started API, is reported as "Not running". It checks the API
only, not the Dashboard dev server:

- API process is running and listening on its port (`PORT` in `.env`, default 8090)
- API HTTP endpoints are responding (`/health`, `/docs`, `/openapi.json`)

---

## Access Points

| Component | URL | Notes |
|-----------|-----|-------|
| API | http://localhost:8090 | Backend server |
| API Docs | http://localhost:8090/docs | OpenAPI documentation |
| Dashboard | http://localhost:3333 | Docker |
| Dashboard | http://localhost:3333 | Development server (Vite with hot-reload); if 3333 is taken (the Docker dashboard is up), Vite takes the next free port and prints it |

---

## Troubleshooting

### API won't start

1. Check Python version: `python --version` (requires 3.11.5+)
2. Verify virtual environment is activated
3. Check `.env` has valid LLM API keys
4. Review logs: `LOG_LEVEL=DEBUG ./scripts/faultmaven-dev.sh start`

### Dashboard can't connect to API

1. Verify API is running: `curl http://localhost:8090/health`
2. Check CORS settings in `.env`: `CORS_ALLOW_ORIGINS` should include `http://localhost:3333`
3. Verify `VITE_API_URL` in dashboard `.env`

### Extension not working

1. Ensure extension is loaded and enabled in browser
2. Check extension settings: API URL should be `http://localhost:8090`
3. Open browser DevTools → Console for error messages

---

## Next Steps

- [Testing Guide](./testing-standards.md) - Run the test suite
- [Architecture Guide](../architecture/README.md) - Understand the codebase
- [Contributing Guide](../CONTRIBUTING.md) - Submit changes
