# FaultMaven User Guide

Welcome to FaultMaven! This guide will help you get started with the AI-powered troubleshooting copilot.

## 1. System Requirements

* **Python:** Version 3.11.5 or higher
* **Docker & Docker Compose:** For running backing services
* **Browser:** Chrome or Firefox (for the Copilot Extension)

## 2. Installation

### Option A: Docker (Recommended for Users)

1.  **Clone the Repository**
    ```bash
    git clone https://github.com/FaultMaven/faultmaven.git
    cd faultmaven
    ```

2.  **Configure Environment Variables**
    ```bash
    cp .env.example .env
    # Edit .env and add at least one LLM provider API key
    ```

3.  **Start the Stack**
    ```bash
    docker-compose up --build -d
    ```

4.  **Verify Services**
    ```bash
    docker ps --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"
    ```

    You should see:
    ```
    NAMES               STATUS              PORTS
    faultmaven-backend  Up                  0.0.0.0:8090->8000/tcp
    chromadb            Up                  8000/tcp
    redis               Up                  6379/tcp
    ```

### Option B: Local Development Setup

See the **[Development Docs](../development/)** for detailed development setup.

## 3. Core Concepts

FaultMaven uses three main concepts for organizing troubleshooting work:

### Sessions
- **Purpose**: Browser-level context and lifecycle management
- **Duration**: Active while browser is open, can be resumed across restarts
- **Use Case**: Maintains your connection and session state

### Cases
- **Purpose**: Investigation containers for specific problems
- **Duration**: Persistent, can span multiple sessions
- **Use Case**: Track a single incident from start to resolution

### Queries
- **Purpose**: Individual questions or data submissions within a case
- **Duration**: Single request-response cycle
- **Use Case**: Each interaction with the AI agent

**Relationship**: `Session → Contains → Multiple Cases → Each Contains → Multiple Queries`

## 4. Using FaultMaven

### Step 1: Create a Session

Sessions provide browser-level continuity and can be resumed:

```bash
# Create new session
curl -X POST \
  -H "Content-Type: application/json" \
  -d '{
    "client_id": "my-device-123",
    "timeout_minutes": 60,
    "session_type": "troubleshooting"
  }' \
  http://localhost:8090/api/v1/sessions

# Response includes:
# - session_id: Your session identifier
# - session_resumed: Whether an existing session was resumed
# - session_type: The type the session was created with (a resume keeps it;
#   a session_type key in metadata is not the type). A session created before
#   API 15.16.0 reads as "troubleshooting" and keeps its metadata.session_type
#   until a PUT replaces metadata; during a rolling update, a write served by
#   an older server drops the type.
```

### Step 2: Create a Case

Cases represent specific investigations. This call and the turns below need the
bearer token from [Sign In](./quickstart.md#sign-in):

```bash
curl -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "title": "API latency spike investigation",
    "description": "Users reporting slow API responses"
  }' \
  http://localhost:8090/api/v1/cases

# Response includes:
# - case_id: Your case identifier
# - state: Case state (a new case is in inquiry)
```

### Step 3: Upload Data (Optional)

A question, a file, or both together is one turn. Upload a log, metrics, or
configuration file, one per turn:

```bash
curl -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -F "files=@/path/to/your/logfile.log" \
  http://localhost:8090/api/v1/cases/<case-id>/turns
```

### Step 4: Submit Queries

Ask questions or request analysis within your case:

```bash
curl -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -F "query=What are the most common errors in the uploaded logs?" \
  http://localhost:8090/api/v1/cases/<case-id>/turns

# Response includes:
# - agent_response: AI agent response with analysis
# - turn_number: The turn's number in the case
# - case_state: Case state after the turn
```

### Step 5: Continue the Investigation

Continue submitting queries to build your investigation:

```bash
# Follow-up query
curl -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -F "query=Can you propose a solution for the timeout errors?" \
  http://localhost:8090/api/v1/cases/<case-id>/turns
```

## 5. Using the Browser Extension

For a better experience, use the **FaultMaven Copilot** browser extension:

1. **Install the Extension**
   - Download from [Chrome Web Store] or [Firefox Add-ons]
   - Or build from source: https://github.com/FaultMaven/faultmaven-copilot

2. **Configure API Connection**
   - Open extension settings
   - Set API URL: `http://localhost:8090` (for local) or your deployed URL
   - The extension will automatically manage sessions and cases

3. **Start Troubleshooting**
   - Click the FaultMaven icon in your browser
   - Create a new case or resume an existing one
   - Upload files, paste logs, or ask questions
   - The AI will guide you through investigation phases

## 6. Main API Endpoints

For programmatic access, these are the core endpoints:

### Session Management
- `POST /api/v1/sessions` - Create or resume a session
- `GET /api/v1/sessions/{session_id}` - Get session details
- `DELETE /api/v1/sessions/{session_id}` - End a session

### Case Management
- `POST /api/v1/cases` - Create a new case
- `GET /api/v1/cases/{case_id}` - Get case details
- `GET /api/v1/cases` - List your cases
- `POST /api/v1/cases/{case_id}/turns` - Submit a question and/or a file to case
- `GET /api/v1/cases/{case_id}/uploaded-files` - List a case's files

### Knowledge Base
- `POST /api/v1/knowledge/documents` - Upload runbooks/docs
- `GET /api/v1/knowledge/documents` - List your documents
- `POST /api/v1/knowledge/search` - Search knowledge base
- `PUT /api/v1/cases/{case_id}/runbook-use` - Choose whether a case's investigation uses runbooks
- `PUT /api/v1/auth/me/preferences` - Set that choice for your new cases

## 7. What a Turn Returns

Each turn answers in prose in `agent_response`: an analysis, a question back to
you, a request for more data, or a proposed solution. `suggested_actions` lists
what you can do next, when there is something: pick a reply, answer in your own
words, run a command, or send the data it names. `case_state` is the case's state after the turn.

## 8. Advanced Features

### Multi-Session Support
- Maintain multiple concurrent troubleshooting sessions
- Resume sessions across browser restarts using `client_id`
- Access sessions from multiple devices

### Knowledge Base Integration
- Upload your team's runbooks and documentation
- An investigation searches them when one could help, and its reply lists the ones it used
- What you upload is private to you until you share it with a team
- The runbooks that ship with FaultMaven are left out until you turn them on. You can set
  that, or turn runbooks off, for one case or for all your new cases: [Runbooks in investigations](../guides/knowledge-base.md#runbooks-in-investigations)

### Case Lifecycle
A case starts in **inquiry**, where the problem is stated and confirmed, and
moves to **investigating**, where causes are tested and a solution is proposed.
It ends **resolved** or **closed**. See
[investigation-lifecycle-logic.md](../architecture/investigation-engine/investigation-lifecycle-logic.md).

## 9. Configuration

### Environment Variables

Settings go in `.env`. Start from [`.env.example`](../../.env.example); the
[environment variable reference](../development/environment-variables.md) describes them.

Redaction of the text sent to a model is off by default. `SANITIZE_PII=true` turns it on
for secrets such as API keys. Finding personal data such as email addresses also needs a
Presidio analyzer at `PRESIDIO_ANALYZER_URL` that answers when the API starts: see
[PII Sanitization Configuration](../operations/security/pii-sanitization-configuration.md).

### Supported LLM Providers

FaultMaven supports 9 LLM providers. The **default is Google Gemini on
`gemini-3.8-flash`** — set `GEMINI_API_KEY` and nothing else is required.
Models below are each provider's default first; the full picker list lives in
[adding-llm-providers.md](../guides/adding-llm-providers.md).

- **Google Gemini** (default): `gemini-3.8-flash`, `gemini-3.7-flash`, `gemini-3.5-flash`, `gemini-3.5-flash-lite`
- **OpenAI**: `gpt-6-luna`, `gpt-5.6-luna`, `gpt-5.4-mini`
- **Anthropic**: `claude-sonnet-4-6`, `claude-opus-4-6`, `claude-haiku-4-5-20251001`
- **Fireworks AI**: `deepseek-v4-flash`, `deepseek-v3`
- **Groq**: `openai/gpt-oss-20b`, `openai/gpt-oss-120b` — Groq's only models that enforce a schema natively, and the only chat models it still serves. The Llama ids this list used to carry are decommissioned and 404 with `model_not_found` (#1381)
- **Cohere**: `command-r-plus`, `command-r`
- **HuggingFace**: open-source models (no tool calling — not recommended for the investigation role)
- **OpenRouter**: multi-provider access
- **Local**: Ollama, vLLM, or any OpenAI-compatible server

## 10. Troubleshooting

### Common Issues

**Connection Refused**
```bash
# Check if services are running
docker ps
# Restart if needed
docker-compose restart
```

**API Key Errors**
```bash
# Verify your .env file has at least one LLM provider API key
# (prints the names of the keys that have a value, never the values)
grep -oE '^(export +)?[A-Z0-9_]*API_KEY=.' .env | sed -E 's/^export +//; s/=.*//'
```

**Session Expired**
```bash
# Sessions expire after timeout_minutes (default: 30)
# Create a new session or use client_id for resumption
```

**Service Health Check**
```bash
# Check all services are healthy
curl http://localhost:8090/health/dependencies
```

## 11. Next Steps

- **[API Documentation](../reference/api/README.md)** - Complete API reference
- **[Architecture Overview](../architecture/architecture-overview.md)** - System design
- **[Contributing Guidelines](../CONTRIBUTING.md)** - Contributing to FaultMaven
- **[Security Guide](../operations/security/README.md)** - Security and privacy features

## 12. Support

- **GitHub Issues**: https://github.com/FaultMaven/faultmaven/issues
- **Discord Community**: https://discord.com/faultmaven
- **Email**: support@faultmaven.ai

---

**Last Updated**: 2025-10-12
**Version**: 2.0
