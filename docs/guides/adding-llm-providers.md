# LLM Provider Documentation

This guide documents FaultMaven's **centralized provider registry system** with comprehensive multi-LLM support, including all 9 supported providers and instructions for adding new ones.

## Architecture Overview

FaultMaven's LLM system is built on **clean architecture principles** with:

- **Interface-Based Design**: Providers subclass `BaseLLMProvider`; the router implements `ILLMProvider`
- **Centralized Registry**: Single `PROVIDER_SCHEMA` manages all provider configurations
- **Automatic Fallback Chains**: Primary → Fireworks → OpenAI → Local (based on available API keys)
- **Dependency Injection**: the router is injected as `ILLMProvider` throughout the system
- **Health Monitoring**: Real-time provider availability and performance tracking
- **Zero-Configuration Setup**: Providers auto-initialize based on environment variables

## Currently Supported Providers (9 Total)

FaultMaven supports 7 LLM providers out of the box with automatic registration:

| Provider | Type | Best For | Auto-Fallback Priority |
|----------|------|----------|------------------------|
| **Fireworks AI** | Commercial | High-performance, cost-effective | ♥1st (after primary) |
| **OpenAI** | Commercial | Highest quality responses | ♥2nd (reliable fallback) |
| **Anthropic** | Commercial | Reasoning, code analysis | User-configurable primary |
| **Google Gemini** | Commercial | Multimodal, large context | User-configurable primary |
| **Hugging Face** | Open Source | Research, experimentation | User-configurable primary |
| **OpenRouter** | Aggregator | Multi-provider access | User-configurable primary |
| **Local** | Self-Hosted | Privacy, customization | ♥3rd (always available) |

### 1. Fireworks AI

**Best for**: Fast inference, cost-effective, open source models

```bash
# Environment Configuration
FIREWORKS_API_KEY="fw_your_api_key"
CHAT_MODEL="accounts/fireworks/models/deepseek-v4-flash"
CHAT_PROVIDER="fireworks"
```

**Available Models** (the dashboard picker's list; any model id may still be
named by `CHAT_MODEL` (or a role's `<ROLE>_MODEL`), it just prices as unpriced if the table has no
rate for it):
- `accounts/fireworks/models/deepseek-v4-flash` (Default)
- `accounts/fireworks/models/deepseek-v3`

**Features**: High performance, competitive pricing. Structured output is
BEST_EFFORT here — fine for cheap classifier/synthesis roles, not for the
primary CHAT/investigation role.

### 2. OpenAI

**Best for**: Highest quality responses, most reliable

```bash
# Environment Configuration
OPENAI_API_KEY="sk-your_openai_key"
CHAT_MODEL="gpt-6-luna"
CHAT_PROVIDER="openai"
```

**Available Models**:
- `gpt-6-luna` (Default — the spec file's `openai` default; reasons by default, see below)
- `gpt-5.4-mini`, `gpt-5.6-luna`, and the rest of the `gpt-5.x` family (reasoning models; see below)
- `o1` / `o3` / `o4` series (reasoning models; see below)
- `gpt-4o`, `gpt-4o-mini`, `gpt-4.1-mini` remain PRICED and usable if
  pinned explicitly, but were removed from the dashboard picker as
  superseded — the picker offers `gpt-6-luna`, `gpt-5.6-luna` and `gpt-5.4-mini`.

**Features**: Best response quality, extensive capabilities, higher cost.

#### Reasoning-family models

The `gpt-5.x` and o-series models bill **hidden reasoning tokens against the same budget the visible answer is drawn from** (`max_completion_tokens`, which these families require in place of `max_tokens`). An uncapped call can therefore spend nearly its whole budget reasoning and return a truncated stub — while reporting success. `OpenAIProvider` sets `reasoning_effort` on three call shapes:

| Call shape | Effort | Why |
|------------|--------|-----|
| Carries `tools` | `"none"` | The gpt-5.6 family and gpt-6-luna reject function tools on `/v1/chat/completions` unless reasoning is explicitly disabled |
| Carries `response_format`, no tools | `"low"` | Hidden reasoning must not starve the schema JSON and truncate it |
| Plain chat — neither of the above | `"none"`, and only for families that reason by **default** | Nothing else caps these; server-side default reasoning otherwise competes with the answer for one budget |

The two **no-tools** rows are the shape defaults, resolved through one helper (`_shape_default_effort`) so that policy has a single home. The tools row is not: `"none"` is a hard API constraint for the `gpt-5.6` family and `gpt-6-luna` and is set inside the `if tools:` block, before the helper is reached — extending `_shape_default_effort` will not change what tool calls send. A caller can refine the no-tools defaults per call with a **reasoning intent** — see below.

The plain-chat cap is scoped to `_DEFAULT_REASONING_MODEL_FAMILIES` (currently `gpt-5.6` and `gpt-6-luna`), the families that reason without being asked. Models that accept the parameter but stay silent unless asked — `gpt-5`, `gpt-5.4-mini`, `o1`, `o3-mini` — are deliberately left alone, since forcing the parameter there would change behaviour on models that never had the problem. In all three cases an explicit `reasoning_effort` from the caller still wins: the provider sets its value before merging caller kwargs.

Adding a new default-reasoning family is a deliberate act. Extend `_DEFAULT_REASONING_MODEL_FAMILIES` only after probing the model, because the constraints that define the family — rejecting non-default `temperature`, rejecting tools without `reasoning_effort: "none"` — are verified per family rather than inferred from the version number.

A provider whose adapter switches a model's reasoning off beside tools overrides `tools_disable_reasoning(model)` (default False). The investigation engine then lets the tool loop gather only, and asks for the answer in a call without tools, which does reason (#3625).

> Note for grounded-generation paths (case-evidence answers, document conversion, intent classification): these supply their own context and ask the model to answer strictly from it, so hidden reasoning buys little and competes directly with the answer for the token budget. That is why the plain-chat default is `"none"` rather than `"low"`.

#### Caller-declared reasoning intent (#1118)

A call site can state *what it needs from reasoning* rather than leaving the provider to infer it from call shape, by passing `reasoning_intent` to `LLMRouter.route()`:

| Intent | Meaning | OpenAI | Gemini |
|--------|---------|--------|--------|
| `EXTRACTION` | Grounded transformation of supplied context | the shape's own minimum (`"none"` on plain gpt-5.6 and gpt-6-luna, else `"low"`) | `thinkingLevel: "low"` on 3.x, **every** shape |
| `INFERENCE` | Reasoning over candidates | `"medium"` | no `thinkingConfig` — native dynamic thinking **is** the honoured translation |
| *(absent — most calls)* | — | the shape defaults above, unchanged | the shape default, unchanged |

The first call site to declare an intent is the tool-less structured turn
(`_route_toolless_turn_single_shot`, fm#1116) — see
[Orchestration Capabilities §5.5](../architecture/investigation-engine/orchestration-capabilities.md#55-generation-path-selection-v61).
Every other call leaves the shape default in place.

Three rules govern it, and a new provider must honour all three:

1. **Hard model constraints override caller intent.** The forced `"none"` for tools on gpt-5.6 and gpt-6-luna stays exactly as it is; intent never produces a request the API would reject.
2. **An intent that cannot be applied is logged, never silently dropped** — WARNING for `INFERENCE`, INFO for `EXTRACTION`. Say what actually happened: `_caps_reasoning_effort` returning False means *this provider/model does not take the parameter*, **not** *this model does not reason* (OpenRouter returns False for models that all reason). An intent that *was* delivered is not reported as a failure.
3. **`INFERENCE` requires `min_output_tokens`** (#1117). It lifts starvation guards, and the output floor is what makes that safe. `route()` raises `ValueError` without it — and a provider whose guard is being lifted must **refuse on its own** too, because `milestone_engine` binds a concrete provider and sends to it directly (`dispatch.send_to_model`), bypassing the router. Refusal restores the *shape default*; it must never impose a restriction the default did not apply.

#### Merging caller kwargs — use the base helper

Providers that build an OpenAI-style payload must merge leftover kwargs with:

```python
self._merge_extra_kwargs(payload, kwargs, model=effective_model)
```

**Never** hand-roll `payload.update({k: v for k, v in kwargs.items() if v is not None})`. Routing-level knobs — `ROUTER_LEVEL_KWARGS` in `providers/base.py`, the union of `ROUTER_CONSUMED_KWARGS` (`case_id`, `conversion_id`, `bypass_cache`, `provider_override`, `data_type`: used by the router, never forwarded on a routed call) and `FORWARDED_KNOB_KWARGS` (`cache_prompt`, `reasoning_intent`, `min_output_tokens`: forwarded to `_generate()`, which translates or pops them) — are not API fields; a provider that merges them raw sends them as body fields and is rejected by any OpenAI-compatible endpoint. That includes calls that never touch the router: `milestone_engine` binds a concrete provider when `DA_PROVIDER` is set and sent it `case_id` and `provider_override` (#2002; the caller now omits them, the discard is the provider-side defence). The helper discards the whole set (logging any intent it cannot act on) and then merges what remains. Pop a knob yourself only if your provider genuinely translates it.

`tests/unit/infrastructure/llm/test_router_knobs_never_reach_a_provider.py` derives its matrix from `PROVIDER_SCHEMA` and fails for any registered provider whose request body carries one of those knobs, and it pins that the three constants in `providers/base.py` are exactly `LLMRouter.route`'s signature. The same file drives a real `LLMRouter` → `ProviderRegistry` → adapter and asserts that no key left at `None` reaches a body (an adapter that tests key presence must test truthiness instead). A new `route()` keyword must be listed in `ROUTER_CONSUMED_KWARGS` or `FORWARDED_KNOB_KWARGS` (both discarded by every provider that does not translate them) or in `PROVIDER_API_KWARGS` (forwarded). A newly registered provider also needs a response double in that file's `_RESPONSE_BY_PROVIDER`. `tests/unit/infrastructure/llm/providers/test_reasoning_intent.py` covers the reasoning knobs' translation and logging.

### 3. Anthropic (Claude)

**Best for**: Advanced reasoning, code analysis, complex problem solving

```bash
# Environment Configuration
ANTHROPIC_API_KEY="sk-ant-your_key"
CHAT_MODEL="claude-sonnet-4-6"  # Default
CHAT_PROVIDER="anthropic"
```

**Available Models**:
- `claude-sonnet-4-6` (Default)
- `claude-opus-4-6` (Highest capability, most expensive)
- `claude-haiku-4-5-20251001` (Fastest, most cost-effective)

**Features**:
- Exceptional reasoning and analysis capabilities
- Large context windows (200K tokens)
- Strong code understanding and generation
- Enhanced safety and helpfulness
- Excellent for troubleshooting complex system issues

### 4. Google Gemini

**Best for**: Multimodal capabilities, Google ecosystem integration

```bash
# Environment Configuration
GEMINI_API_KEY="your_google_ai_key"
CHAT_MODEL="gemini-3.8-flash"
CHAT_PROVIDER="gemini"
```

**This is the shipped default provider and model** — the configuration above
is what runs when a deployment sets only `GEMINI_API_KEY`.

**Available Models**:
- `gemini-3.8-flash` (Default; native vision, tool calling, STRICT structured
  output. Runs the reduced 3.7+ API surface — the adapter applies it
  automatically by model version)
- `gemini-3.7-flash`
- `gemini-3.5-flash`
- `gemini-3.5-flash-lite` (cheapest; the shipped classifier/synthesis model)

**Features**: Large context windows, multimodal input, competitive pricing.

### 5. Hugging Face

**Best for**: Open source models, research, experimentation

```bash
# Environment Configuration
HUGGINGFACE_API_KEY="hf_your_token"
CHAT_MODEL="meta-llama/Llama-3.3-70B-Instruct"
CHAT_PROVIDER="huggingface"
```

**Default model**: `meta-llama/Llama-3.3-70B-Instruct`. Requests go to Hugging Face's OpenAI-compatible router (`https://router.huggingface.co/v1/chat/completions`), which serves any model a live inference provider maps. `HUGGINGFACE_API_URL` overrides the base with another billed, OpenAI-compatible Hugging Face base. A self-hosted OpenAI-compatible server, TGI included, is configured as the `local` provider (`LOCAL_LLM_URL`), which is priced as known-free. Router calls are billed by the serving provider, so they are not priced as free: an unlisted model counts as unpriced.

**Features**: Access to thousands of open source models, free tier available.

### 6. OpenRouter

**Best for**: Access to multiple providers, cost optimization

```bash
# Environment Configuration
OPENROUTER_API_KEY="sk-or-your_key"
CHAT_MODEL="anthropic/claude-3-sonnet"
CHAT_PROVIDER="openrouter"
```

**Available Models**:
- `anthropic/claude-3-sonnet`
- `openai/gpt-4`
- `meta-llama/llama-3-8b-instruct`

**Features**: One API for multiple providers, competitive pricing, provider flexibility.

### 7. Local (Self-Hosted) - Container-Based Service

**Best for**: Privacy, customization, cost control

```bash
# Environment Configuration (no API key needed)
LOCAL_LLM_URL="http://localhost:8080"           # Default container endpoint
CHAT_MODEL="unsloth-DeepSeek-R1-Distill-Qwen-1.5B-GGUF"  # Model directory name
CHAT_PROVIDER="local"
```

**Container-Based LLM Service**: FaultMaven includes a Docker-based local LLM service with automated lifecycle management:

```bash
# Service Management Commands
./scripts/local_llm_service.sh start <model_name>  # Start LLM container
./scripts/local_llm_service.sh stop                # Stop LLM service
./scripts/local_llm_service.sh status              # Show service status and model consistency
./scripts/local_llm_service.sh check               # Auto-fix model mismatches
./scripts/local_llm_service.sh restart <model>     # Restart with new model
```

**Automatic Model Management**:
- **Model Verification**: Automatically detects when running model differs from the configured `CHAT_MODEL`
- **Auto-Restart**: Stops wrong model and starts correct one automatically
- **Health Monitoring**: Continuous health checks with service discovery
- **Resource Management**: Configurable CPU cores and memory limits

**Supported Servers**:
- **llama.cpp server** (Default, Docker-based) - Recommended
- Ollama
- vLLM
- Text Generation Inference
- Custom OpenAI-compatible servers

**Features**:
- **Complete Privacy**: No external dependencies, local processing only
- **Container Isolation**: Clean, reproducible deployments
- **Model Consistency**: Automatic verification and restart on mismatch
- **Resource Control**: Configurable CPU/memory allocation
- **Zero Configuration**: Auto-detects models from configured directory

## Provider Selection Guide

### By Use Case

| Use Case | Primary Provider | Recommended Fallback Chain | Rationale |
|----------|------------------|----------------------------|----------|
| **Production SRE/DevOps** | `fireworks` | → `openai` → `local` | Speed + reliability + cost-effectiveness |
| **Enterprise Troubleshooting** | `anthropic` | → `openai` → `fireworks` | Advanced reasoning + enterprise support |
| **Development/Testing** | `local` | → `fireworks` → `openai` | Privacy + cost control + good fallbacks |
| **Research & Experimentation** | `huggingface` | → `gemini` → `fireworks` | Model variety + cutting-edge capabilities |
| **Multi-Provider Flexibility** | `openrouter` | → `anthropic` → `openai` | Provider diversity + unified billing |
| **Cost-Conscious** | `fireworks` | → `local` → `huggingface` | Low cost + local fallback |
| **Maximum Privacy** | `local` | → (none - local only) | Complete data control |

### Performance Characteristics

| Provider | Speed | Quality | Reliability | Cost | Context Window |
|----------|-------|---------|-------------|------|--------------|
| **Fireworks AI** | ★★★★★ | ★★★★☆ | ★★★★★ | ★★★★★ | 8K-32K |
| **OpenAI** | ★★★★☆ | ★★★★★ | ★★★★★ | ★★★☆☆ | 128K |
| **Anthropic** | ★★★☆☆ | ★★★★★ | ★★★★★ | ★★★☆☆ | 200K |
| **Google Gemini** | ★★★★☆ | ★★★★☆ | ★★★★☆ | ★★★★☆ | 2M |
| **HuggingFace** | ★★☆☆☆ | ★★★☆☆ | ★★★☆☆ | ★★★★★ | Varies |
| **OpenRouter** | ★★★★☆ | ★★★★☆ | ★★★★☆ | ★★★★☆ | Varies |
| **Local** | ★★★☆☆* | ★★★☆☆* | ★★★★★ | ★★★★★ | Model-dependent |

*Local performance depends on hardware configuration

## Centralized Provider Registry System

FaultMaven's provider system is built around a **centralized registry** that implements clean architecture principles with interface-based design.

### Architecture Components

```python
# The router's interface (models/interfaces.py): what callers hold
class ILLMProvider(ABC):
    @abstractmethod
    async def route(self, prompt=None, **kwargs) -> LLMResponse: ...

# A provider (infrastructure/llm/providers/base.py): reached only through
# infrastructure/llm/dispatch.send_to_model, which checks the call first
class BaseLLMProvider(ABC):
    @abstractmethod
    async def _generate(self, prompt=None, **kwargs) -> LLMResponse: ...

# Registry Implementation (infrastructure/llm/providers/registry.py)
class ProviderRegistry:
    def __init__(self):
        self._initialize_from_environment()  # Auto-discovery

# Global Access
registry = get_registry()  # Singleton instance

# Dependency Injection Integration
container.get_llm_provider()  # Returns the router (ILLMProvider)
```

### Data-Driven Provider Schema

All providers are defined in a single `PROVIDER_SCHEMA` configuration:

```python
PROVIDER_SCHEMA = {
    "anthropic": {
        "api_key_var": "ANTHROPIC_API_KEY",
        "provider_class": AnthropicProvider,  # A BaseLLMProvider
        "confidence_score": 0.85,
        "timeout": 30
    },
    # ... 8 other providers
}
```

### Intelligent Fallback Chain System

The registry implements sophisticated fallback logic with confidence scoring:

```python
# Automatic fallback chain construction
class ProviderRegistry:
    def _setup_fallback_chain(self, primary_provider: str):
        # Primary provider first
        chain = [primary_provider] if primary_provider in self._providers else []

        # Add high-reliability fallbacks
        fallback_order = ["fireworks", "openai", "local"]
        for provider in fallback_order:
            if provider != primary_provider and provider in self._providers:
                chain.append(provider)

        self._fallback_chain = chain
```

**Fallback Decision Logic**:
1. **Primary Provider**: User-configured via `CHAT_PROVIDER`
2. **First Fallback**: Fireworks AI (high performance + reliability)
3. **Second Fallback**: OpenAI (maximum reliability)
4. **Final Fallback**: Local (always available, no external dependency)

**Confidence-Based Routing**:
```python
async def route_request(self, prompt: str, confidence_threshold: float = 0.8):
    for provider_name in self._fallback_chain:
        try:
            response = await send_to_model(provider, prompt=prompt)
            if response.confidence >= confidence_threshold:
                return response  # Success
        except Exception:
            continue  # Try next provider
    raise Exception("All providers failed")
```

**Real-World Fallback Examples**:
- **Enterprise**: `anthropic` → `openai` → `fireworks` → `local`
- **Cost-Optimized**: `fireworks` → `local` → `openai`
- **Research**: `huggingface` → `gemini` → `fireworks` → `local`
- **Privacy-First**: `local` → (no fallback - local only)

### Comprehensive Health Monitoring

The registry provides real-time health monitoring integrated with the dependency injection system:

```python
# Health Monitoring Integration
from faultmaven.container import container
from faultmaven.infrastructure.llm.providers.registry import get_registry

# Container-level health check
health = container.health_check()
print(f"Overall Status: {health['status']}")  # healthy | degraded | not_initialized

# Provider-specific status
registry = get_registry()
status = registry.get_provider_status()

for name, info in status.items():
    availability = "✅" if info['available'] else "❌"
    models = ", ".join(info['models'][:2])  # Show first 2 models
    confidence = info['confidence_score']
    in_chain = "⚡" if info['in_fallback_chain'] else "⏸️"

    print(f"{availability} {name:<12} | Models: {models:<30} | Confidence: {confidence} | {in_chain}")
```

**Example Health Output**:
```
Provider Health Status:
✅ fireworks    | Models: deepseek-v4-flash, deepseek-v3        | Confidence: 0.9  | ⚡
✅ openai       | Models: gpt-6-luna, gpt-5.6-luna, gpt-5.4-mini | Confidence: 0.85 | ⚡
✅ anthropic    | Models: claude-sonnet-4-6, claude-opus-4-6     | Confidence: 0.85 | ⚡
✅ gemini       | Models: gemini-3.8-flash, gemini-3.7-flash     | Confidence: 0.8  | ⚡
✅ local        | Models: Phi-3-mini-128k-instruct-onnx           | Confidence: 0.6  | ⚡

Fallback Chain: anthropic → fireworks → openai → local
```

**HTTP Health Endpoint**:
```bash
# Check via API
curl http://localhost:8090/health/dependencies

# Response includes provider status
{
  "status": "healthy",
  "components": {
    "llm_provider": true,
    "provider_count": 4,
    "fallback_chain_length": 4
  }
}
```

### Zero-Configuration Auto-Discovery

Providers auto-initialize based on environment variables with **zero manual configuration**:

```bash
# Environment-Based Auto-Discovery
# Set any combination - system automatically detects and configures

FIREWORKS_API_KEY="fw_your_key"           # ✅ Fireworks auto-enabled
OPENAI_API_KEY="sk_your_openai_key"       # ✅ OpenAI auto-enabled
ANTHROPIC_API_KEY="sk-ant-your_key"       # ✅ Anthropic auto-enabled
GEMINI_API_KEY="your_google_ai_key"       # ✅ Gemini auto-enabled
# HUGGINGFACE_API_KEY not set             # ❌ HuggingFace disabled
# OPENROUTER_API_KEY not set              # ❌ OpenRouter disabled
LOCAL_LLM_URL="http://localhost:11434"    # ✅ Local auto-enabled (no API key needed)

# Primary provider selection
CHAT_PROVIDER="anthropic"  # Creates: anthropic → fireworks → openai → local
```

**Auto-Discovery Process**:
1. **Schema Scanning**: System scans `PROVIDER_SCHEMA` for all 7 providers
2. **API Key Detection**: Checks environment for each provider's `api_key_var`
3. **Provider Initialization**: Creates `ProviderConfig` and instantiates provider class
4. **Availability Testing**: Calls `provider.is_available()` to verify configuration
5. **Chain Construction**: Builds fallback chain with primary first, then reliability order
6. **Health Monitoring**: Continuous monitoring of all initialized providers

**Example Initialization Log**:
```
✅ Provider 'anthropic' initialized successfully
✅ Provider 'fireworks' initialized successfully
✅ Provider 'openai' initialized successfully
❌ Provider 'gemini' not available (missing API key)
✅ Provider 'local' initialized successfully
Provider fallback chain: anthropic → fireworks → openai → local
```

### Provider Discovery

List all available providers:

```python
from faultmaven.infrastructure.llm.providers.registry import get_registry

registry = get_registry()

# All configured providers
print("Available:", registry.get_available_providers())

# All possible providers (from schema)
print("All options:", registry.get_all_provider_names())

# Current fallback chain
print("Fallback chain:", registry.get_fallback_chain())
```

## Adding New Providers

The centralized registry system makes adding providers extremely simple through **data-driven configuration**.

### Quick Add (Schema-Only Configuration)

### Step 1: Add to Provider Schema

Edit `faultmaven/infrastructure/llm/providers/registry.py` and add your provider to `PROVIDER_SCHEMA`. For **OpenAI-compatible providers**, you can reuse existing classes:

```python
PROVIDER_SCHEMA = {
    # ... existing providers ...

    # Example: Adding Together AI (OpenAI-compatible)
    "together": {
        "api_key_var": "TOGETHER_API_KEY",
        "default_base_url": "https://api.together.xyz/v1",
        "provider_class": OpenAIProvider,  # Reuse existing OpenAI class
        "timeout": 30,
        "confidence_score": 0.8
    },

    # Example: Adding Cohere (needs custom provider class)
    "cohere": {
        "api_key_var": "COHERE_API_KEY",
        "default_base_url": "https://api.cohere.ai/v1",
        "provider_class": CohereProvider,  # New custom class needed
        "timeout": 30,
        "confidence_score": 0.8
    }
}
```

### Step 2: Environment Configuration (Auto-Discovery)

Once added to the schema, users can immediately use the new provider:

```env
# Together AI Configuration
TOGETHER_API_KEY="your-together-api-key"
CHAT_PROVIDER="together"  # Set as primary
CHAT_MODEL="meta-llama/Llama-2-70b-chat-hf"

# Multiple providers for fallback
FIREWORKS_API_KEY="fw_backup_key"  # Automatic fallback
OPENAI_API_KEY="sk_backup_key"     # Second fallback

# Result: together → fireworks → openai → local
```

**That's it!** The new provider:
1. ✅ Auto-initializes on application start
2. ✅ Integrates with dependency injection system
3. ✅ Appears in health monitoring
4. ✅ Participates in fallback chains
5. ✅ Works with all existing FaultMaven features

## Custom Provider Implementation

**When needed**: If existing provider classes (OpenAI, Local, etc.) don't work with your API format.

### Interface Compliance Requirements

A custom provider subclasses `BaseLLMProvider` (`infrastructure/llm/providers/base.py`). It does NOT implement `ILLMProvider`: that is the router's interface (`route`), and a provider has no public send method. Every call reaches the provider's `_generate` through `infrastructure/llm/dispatch.send_to_model` (#1998).

### Step 1: Create Provider Class

**Interface Requirements**: the abstract members of `BaseLLMProvider`:

```python
# infrastructure/llm/providers/base.py (abstract members)
class BaseLLMProvider(ABC):
    @property
    @abstractmethod
    def provider_name(self) -> str: ...      # return self.LABEL

    @abstractmethod
    async def _generate(self, prompt=None, model=None, max_tokens=1000,
                        temperature=0.7, **kwargs) -> LLMResponse:
        """One request to your API; called only by the dispatch."""

    @abstractmethod
    def is_available(self) -> bool:
        """Check if provider is properly configured"""

    @abstractmethod
    def get_supported_models(self) -> List[str]:
        """Get list of supported models"""
```

Create `faultmaven/infrastructure/llm/providers/cohere_provider.py`:

```python
"""
Cohere LLM provider implementation.
"""

import aiohttp
from typing import List, Optional

from .base import BaseLLMProvider, LLMResponse, ProviderConfig


class CohereProvider(BaseLLMProvider):
    """Cohere LLM provider"""

    #: The label the model dispatch reads statically for its reports (#1998);
    #: ``provider_name`` returns it, and responses carry it as ``provider``.
    LABEL = "cohere"

    @property
    def provider_name(self) -> str:
        return self.LABEL

    def is_available(self) -> bool:
        """Interface method: Check if provider is properly configured"""
        return bool(
            self.config.api_key and
            self.config.base_url and
            self.config.models
        )

    def get_supported_models(self) -> List[str]:
        """Interface method: Get list of supported models"""
        return self.config.models.copy()

    async def _generate(
        self,
        prompt: Optional[str],
        model: Optional[str] = None,
        max_tokens: int = 1000,
        temperature: float = 0.7,
        **kwargs
    ) -> LLMResponse:
        """Send one request to the Cohere API.

        Called by ``dispatch.send_to_model`` after its model-content check,
        with plain ``str`` text and plain message dicts, every argument by
        keyword.
        """

        self._start_timing()

        # Get effective model
        effective_model = self.get_effective_model(model)

        # Cohere-specific API format
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json"
        }

        payload = {
            "model": effective_model,
            "prompt": prompt,  # Cohere uses 'prompt' not 'messages'
            "max_tokens": max_tokens,
            "temperature": temperature,
            **kwargs
        }

        # Make API request. POST through post_waiting_out_rate_limits (from
        # .base), never session.post: it waits out a 429 by the shared policy.
        async with aiohttp.ClientSession() as session:
            async with post_waiting_out_rate_limits(
                session,
                f"{self.config.base_url}/generate",
                headers=headers,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=self.config.timeout),
            ) as response:

                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(
                        f"Cohere API error {response.status}: {error_text}"
                    )

                data = await response.json()

                # Extract Cohere response format
                content = data["generations"][0]["text"]
                content = self._validate_response_content(content)

                # Normalise the provider's stop reason. REQUIRED — see
                # "Reporting why generation stopped" below.
                stop_reason = normalize_stop_reason(data.get("finish_reason"))

                # Calculate usage metrics
                tokens_used = data.get("meta", {}).get("billed_units", {}).get("input_tokens", 0)
                tokens_used += data.get("meta", {}).get("billed_units", {}).get("output_tokens", 0)

                response_time = self._get_response_time_ms()

                return LLMResponse(
                    content=content,
                    confidence=self.config.confidence_score,
                    provider=self.provider_name,
                    model=effective_model,
                    tokens_used=tokens_used,
                    response_time_ms=response_time,
                    stop_reason=stop_reason,
                )
```

### Reporting why generation stopped

Every provider API says why it stopped generating, and each says it
differently: OpenAI `finish_reason: "length"`, Anthropic `stop_reason:
"max_tokens"`, Gemini `finishReason: "MAX_TOKENS"`, Cohere a top-level
`finish_reason: "MAX_TOKENS"`, Ollama `done_reason: "length"`, llama.cpp a
`stopped_limit` boolean. Map it with `normalize_stop_reason()` from
`.base`, or an OpenAI-shaped `choices[]` entry with `choice_stop_reason()`,
and pass the result as `stop_reason`. A refusal stated in the provider's own
field (`message.refusal`, Gemini's `promptFeedback.blockReason`) maps to
`CONTENT_FILTER`, never to `STOP` or `UNKNOWN` with empty content (#2694).

This is not optional bookkeeping. A response cut at the output cap arrives as
an ordinary HTTP 200 with a body and a token count; without this field it is
indistinguishable from a complete one, and downstream it gets cited,
persisted, and reasoned over as if it were whole (#1094). `LLMResponse.is_truncated`
is what consumers read, and the shared
`infrastructure/llm/truncation.generate_with_truncation_retry` is what most of
them do about it.

Three rules:

- **Leave it `UNKNOWN` when the API tells you nothing.** Do not map silence to
  `STOP`. `UNKNOWN` is a real state meaning "no signal", and it is what keeps a
  parse gap from silently reading as "finished fine".
- **Do not map a safety block to `MAX_TOKENS`.** They both cut the body short,
  but retry-bigger is the right recovery for one and pure waste for the other.
  `CONTENT_FILTER` exists for this.
- **Never substitute a placeholder string into `content`.** Writing
  `"[Response truncated...]"` where an answer should be pushes the problem into
  text that then has to be string-matched back out somewhere else. Report the
  reason and return whatever content there is, even if that is `""`.

### Step 2: Register with Schema and Container

**Import and Schema Registration** in `faultmaven/infrastructure/llm/providers/registry.py`:

```python
# Import new provider class
from .cohere_provider import CohereProvider

# Add to centralized schema
PROVIDER_SCHEMA = {
    # ... existing providers ...

    "cohere": {
        "api_key_var": "COHERE_API_KEY",
        "default_base_url": "https://api.cohere.ai/v1",
        "provider_class": CohereProvider,  # A BaseLLMProvider subclass
        "timeout": 30,
        "confidence_score": 0.8
    }
}
```

**Dependency Injection Integration**: The registry automatically integrates with the DI container:

```python
# container.py automatically uses the registry
def _create_infrastructure_layer(self):
    # LLMRouter automatically includes all registry providers
    self.llm_provider: ILLMProvider = LLMRouter()

# Services receive providers through interface
class AgentService:
    def __init__(self, llm_provider: ILLMProvider, ...):
        self.llm_provider = llm_provider  # Works with any ILLMProvider implementation
```

### Step 3: Package Integration

**Update Package Exports** in `faultmaven/infrastructure/llm/providers/__init__.py`:

```python
from .cohere_provider import CohereProvider

__all__ = [
    # ... existing providers ...
    "CohereProvider",
]
```

**Automatic System Integration**: Once registered, the new provider:

1. ✅ **Auto-Discovery**: Initializes based on `COHERE_API_KEY` environment variable
2. ✅ **One way in**: Reached only through the model dispatch (`send_to_model`), which checks every call's content
3. ✅ **Health Monitoring**: Included in system health checks
4. ✅ **Fallback Integration**: Participates in automatic fallback chains
5. ✅ **Service Integration**: Works with all existing services (AgentService, etc.)
6. ✅ **Testing Support**: Tested through `send_to_model` with `_generate`'s transport a double

## Schema Configuration Options

A provider's models are not schema fields: its default model, picker list,
prices and context-window fallback go in the model spec file,
`faultmaven/config/llm_model_spec.toml` (`docs/architecture/specifications/llm-configuration-design.md`
§"The model spec file"). A provider added to the schema is added there too.

| Field | Required | Description | Example |
|-------|----------|-------------|---------|
| `api_key_var` | No | Environment variable for API key | `"ANTHROPIC_API_KEY"` |
| `default_base_url` | Yes | Default API base URL | `"https://api.anthropic.com/v1"` |
| `provider_class` | Yes | Python class to handle requests | `AnthropicProvider` |
| `timeout` | Yes | Request timeout in seconds | `30` |
| `confidence_score` | Yes | Default confidence for responses | `0.85` |

A `*_var` field NAMES THE ENVIRONMENT VARIABLE THE SETTINGS LAYER ACTUALLY
CONSUMES, or it does not exist. Nothing resolves configuration *through* these
fields — `_create_provider_config` reads each provider's own settings field
directly — so a wrong value never surfaces as a bug, it just misinforms the
next reader. `base_url_var` was removed in #1358 for exactly that: no reader
anywhere, and for `local` it advertised `LOCAL_LLM_BASE_URL` while the code
read `LOCAL_LLM_URL`. Configure a custom base URL through the provider's
settings field (`OPENAI_API_BASE`, `LOCAL_LLM_URL`, …); `default_base_url`
above is the schema key that IS read.

**Timeout Configuration**: one resolver, `provider_timeout(name)` (`infrastructure/llm/provider_timeout.py`), gives a provider its `T`: its `LLM_PROVIDER_TIMEOUT_OVERRIDES` entry when it has one, which can lower `T` as well as raise it; otherwise `LLM_REQUEST_TIMEOUT` (defaults to 30s). Both must be above 0: a value `<= 0` is refused when the settings load. The schema declares no timeout: a slow local model needs an override like any other provider (#2983).

The same `T` bounds the provider's client and each attempt the router's walk makes on it: an attempt runs on its own provider's `T`, clamped to the turn's spendable budget, and a timeout there is recorded against that provider before the walk moves on to the next (`ProviderRegistry.route_request`).

One step asks for more: the answer after a gathering step (#3625) may take `ANSWER_SECONDS` a call where the base is shorter (`allow_call_time`). An `LLM_PROVIDER_TIMEOUT_OVERRIDES` entry still decides for its provider. An adapter that returns True from `tools_disable_reasoning` must build its client's timeout with `client_timeout(self.config.timeout)`, or its client cuts that call at the base.

```bash
# Global default (all providers without an override)
LLM_REQUEST_TIMEOUT=30

# Per-provider overrides for slow models (Fireworks/DeepSeek reasoning,
# local Ollama on cold-cached models). Resolved per provider name.
LLM_PROVIDER_TIMEOUT_OVERRIDES='{"fireworks": 180, "local": 120}'

```

The per-provider override exists because forcing slow providers under the global default produced false timeouts on legitimate long-running reasoning calls, while widening the global default delayed fail-fast behavior for fast providers.

## Testing New Providers

### Registry Testing

```bash
# Test provider registration
source .venv/bin/activate
python -c "
from faultmaven.infrastructure.llm.providers.registry import get_registry
from faultmaven.container import container

registry = get_registry()
print('All providers in schema:', registry.get_all_provider_names())
print('Available providers:', registry.get_available_providers())
print('Fallback chain:', registry.get_fallback_chain())
print()

# Test dependency injection integration
llm_provider = container.get_llm_provider()
print(f'DI Container LLM Provider: {type(llm_provider).__name__}')

# Test health monitoring
health = container.health_check()
print(f'Container Health: {health["status"]}')
"
```

### Interface Compliance Testing

```python
# Test interface implementation
import inspect

from faultmaven.infrastructure.llm.providers.base import BaseLLMProvider
from faultmaven.infrastructure.llm.providers.cohere_provider import CohereProvider

def test_cohere_provider_implements_the_base():
    """CohereProvider is a concrete BaseLLMProvider with no public send method"""
    provider_config = ProviderConfig(
        name="cohere",
        api_key="test-key",
        base_url="https://api.cohere.ai/v1",
        models=["command-r-plus"]
    )

    provider = CohereProvider(provider_config)

    # Verify the implementation
    assert isinstance(provider, BaseLLMProvider)
    assert not inspect.isabstract(CohereProvider)
    assert not hasattr(provider, 'generate')  # no public send: the dispatch is the way in
    assert provider.provider_name == CohereProvider.LABEL
    assert hasattr(provider, 'is_available')
    assert hasattr(provider, 'get_supported_models')

@pytest.mark.asyncio
async def test_cohere_provider_generates_response():
    """Test provider generates valid LLMResponse"""
    # Mock implementation test
    ...
```

### End-to-End Testing

```bash
# Test with real API key
export COHERE_API_KEY="your-test-key"
export CHAT_PROVIDER="cohere"

# Start application
./run_faultmaven.sh

# Test via API
curl -X POST http://localhost:8090/api/v1/query/troubleshoot \
  -H "Content-Type: application/json" \
  -d '{"query": "Test troubleshooting query", "session_id": "test-session"}'

# Should use Cohere provider as primary with fallback chain
```

## Provider Implementation Requirements

### Interface Compliance (Required)

All custom providers **must subclass** `BaseLLMProvider` and implement its abstract members (`ILLMProvider` is the router's interface, not a provider's):

```python
from abc import ABC, abstractmethod

class BaseLLMProvider(ABC):
    @abstractmethod
    async def _generate(self, prompt=None, **kwargs) -> LLMResponse:
        """One request to the API, called only by the dispatch - REQUIRED"""

    @abstractmethod
    def is_available(self) -> bool:
        """Check if provider is properly configured - REQUIRED"""

    @abstractmethod
    def get_supported_models(self) -> List[str]:
        """Get list of supported models - REQUIRED"""
```

### Inheritance Pattern (Recommended)

`BaseLLMProvider` also provides common functionality:

```python
class CustomProvider(BaseLLMProvider):
    """Custom provider with base functionality"""

    LABEL = "custom"  # Unique identifier, read statically by the dispatch

    @property
    def provider_name(self) -> str:
        return self.LABEL

    # Implement required interface methods
    def is_available(self) -> bool: ...
    def get_supported_models(self) -> List[str]: ...
    async def _generate(self, prompt: Optional[str], **kwargs) -> LLMResponse: ...

    # BaseLLMProvider provides:
    # No public send method: every call reaches _generate through
    # infrastructure/llm/dispatch.send_to_model (#1998), which checks
    # model-bound content first.
    # - Timing utilities (_start_timing, _get_response_time_ms)
    # - Model selection (get_effective_model)
    # - Response validation (_validate_response_content)
    # - Configuration management (self.config)
```

### Dependency Injection Integration

Providers must work with the DI container:

```python
# Your provider will be used like this:
from faultmaven.container import container

# Container resolves to ILLMProvider interface
llm_provider: ILLMProvider = container.get_llm_provider()

# Services receive your provider through interface injection
service = AgentService(
    llm_provider=llm_provider,  # Your custom provider
    tools=tools,
    tracer=tracer,
    sanitizer=sanitizer
)
```

**Required Methods Summary**:

- ✅ `async def _generate()` - Core LLM generation (returns `LLMResponse`, with `stop_reason` populated). A provider has no public send method: every call reaches `_generate` through `faultmaven/infrastructure/llm/dispatch.py`'s `send_to_model` (#1998), which checks that the prompt, the messages and the content keywords were minted by `faultmaven/infrastructure/security/model_content.py`, and that every keyword is in its closed set (`GENERATE_KWARGS` — add a keyword your provider reads there), then hands `_generate` plain values by keyword
- ✅ `def is_available()` - Configuration validation (returns `bool`)
- ✅ `def get_supported_models()` - Model listing (returns `List[str]`)
- ✅ `property provider_name` - Unique identifier (returns `str`)

**Optional Capability Methods** (override from `BaseLLMProvider` when needed):

- `def supports_tool_calling(model=None) -> bool` - Whether the model supports OpenAI-compatible function calling. Default: `True`. Override to return `False` for models that don't support tools (e.g. HuggingFace, whose tool support varies per routed provider and is unverified), or that accept the tools API but cannot satisfy `tool_choice=required` in practice (Fireworks' `_TOOL_CALLING_DENYLIST`, currently `minimax-m2p7` only — DeepSeek V3+ *is* tool-capable on Fireworks and is not denylisted). When `False`, the investigation engine falls back to single-shot generation without DA tool use.
- `def get_structured_output_capability(model=None) -> StructuredOutputCapability` - Structured output support level (`STRICT`, `BEST_EFFORT`, `FUNCTION_CALLING`, `NONE`). Default: `BEST_EFFORT`. Override for providers with strict JSON schema support (e.g., OpenAI → `STRICT`).

**Error Handling**:

All HTTP errors from `_generate()` should raise `LLMException` with `status_code`:

```python
from faultmaven.exceptions import LLMException

if response.status != 200:
    error_text = await response.text()
    raise LLMException(
        f"Provider API error {response.status}: {error_text}",
        status_code=response.status,  # Determines retryability (4xx=non-retryable, 5xx/429=retryable)
        provider_error_code=extract_provider_error_code(error_text),
    )
```

The `status_code` drives retry behavior in the router: 4xx errors fail fast (non-retryable), 5xx and 429 errors are retried with backoff. A rate-limit 429 reaches this raise only once `post_waiting_out_rate_limits` has spent the waits `rate_limit_wait` allows for this POST (#2793; the enclosing call's timeout bounds all of a call's waits), and the breaker and provider health do not count it. A quota-exhaustion 429 reaches it at once, and both count it. Default retryability is `False` (fail-fast) — opt in to retries with `retryable=True` for specific transient errors.

**Pass `provider_error_code`, and include the full error body in the message.** Both, because `LLMException.__init__` reads both. `extract_provider_error_code` handles every published body shape in one place, and the code it returns decides the typed `category` (#509) *and* **billing/quota exhaustion** (#548) — an `insufficient_quota` from an OpenAI-compatible surface, or an Anthropic `billing_error`, is classified as `error_code=QUOTA_EXHAUSTED` (always non-retryable, mapped to HTTP 402 at the API) without anyone reading English. Where a provider publishes no code — and most do not — the same chokepoint falls back to matching the body wording, which is why the upstream `error_text` belongs in the message too. A new provider therefore gets correct billing handling for free; you do **not** need to special-case it, and you should not copy a billing table into your adapter. Pass `error_code=QUOTA_EXHAUSTED` explicitly only for a billing signal that is neither the code nor the wording — something this chokepoint structurally cannot see.

There is one shape with no code to pass: a raise where **no response arrived** (an `asyncio.TimeoutError`, which the adapters type as a synthesized `status_code=504`). There is no body there, so `provider_error_code` is correctly absent. Every raise that reads a response body must pass it: a missing code blinds both the category tier (#509) and the billing tier (#548), leaving only the wording and HTTP-status fallbacks. `tests/unit/infrastructure/llm/providers/test_error_category_at_the_boundary.py` derives its cases from `PROVIDER_SCHEMA` and fails when a registered provider's body-reading raise drops the code. The `local` provider is excluded there, and no test checks its three transports for the code.

## Examples of Compatible APIs

Many providers can reuse existing classes:

- **OpenAI-compatible**: OpenRouter, Together AI, many local servers
- **Use**: `OpenAIProvider`

- **Local servers**: Ollama, vLLM, Text Generation Inference
- **Use**: `LocalProvider`

- **Custom APIs**: Anthropic, Cohere, AI21
- **Need**: Custom provider class

## Troubleshooting Guide

### Health Monitoring Commands

```bash
# Check overall system health
curl http://localhost:8090/health/dependencies

# Check provider registry status
python -c "
from faultmaven.infrastructure.llm.providers.registry import get_registry
from faultmaven.container import container

registry = get_registry()
status = registry.get_provider_status()

print('=== Provider Status ===')
for name, info in status.items():
    status_icon = '✅' if info['available'] else '❌'
    chain_icon = '⚡' if info['in_fallback_chain'] else '⏸️'
    print(f'{status_icon} {name:<12} | Confidence: {info["confidence_score"]} | {chain_icon}')

print(f'\nFallback Chain: {" → ".join(registry.get_fallback_chain())}')
print(f'Container Health: {container.health_check()["status"]}')
"
```

### Common Provider Issues

### Model Name Format Issues

Each provider has specific model naming conventions:

```bash
# Provider-specific model formats, as CHAT_MODEL (or a role's <ROLE>_MODEL)
CHAT_MODEL="accounts/fireworks/models/deepseek-v4-flash"  # fireworks: full path required
CHAT_MODEL="gpt-6-luna"                                   # openai: simple name
CHAT_MODEL="claude-sonnet-4-6"                            # anthropic: version-specific
CHAT_MODEL="gemini-3.8-flash"                             # gemini: product-version
CHAT_MODEL="meta-llama/Llama-3.3-70B-Instruct"            # huggingface: org/model
CHAT_MODEL="anthropic/claude-3-sonnet"                    # openrouter: provider/model
CHAT_MODEL="Phi-3-mini-128k-instruct-onnx"                # local: server-dependent
```

**Error**: `Model not found, inaccessible, and/or not deployed`
**Fixes**:
1. Check provider's model catalog/documentation
2. Verify model name case sensitivity
3. Ensure model is available in your region/tier
4. Test with provider's default model first

### Authentication Problems

**Error**: `Invalid API key`, `401 Unauthorized`, or `403 Forbidden`
**Fixes**:
1. **Verify API Key**: Copy-paste carefully, check for extra spaces
2. **Check Permissions**: Ensure key has LLM generation permissions
3. **Validate Format**: Each provider has different key formats:
   ```bash
   OPENAI_API_KEY="sk-..."           # OpenAI format
   ANTHROPIC_API_KEY="sk-ant-..."    # Anthropic format
   FIREWORKS_API_KEY="fw_..."        # Fireworks format
   GEMINI_API_KEY="AIza..."          # Google format
   ```
4. **Test Separately**: Verify key works with provider's official tools
5. **Check Quotas**: Ensure account has remaining credits/quota

### Connection and Configuration Issues

**Error**: `Connection refused`, `404 Not Found`, or `Timeout`
**Fixes**:

1. **Base URL Configuration**:
   ```bash
   # Default URLs (usually correct)
   OPENAI_API_BASE="https://api.openai.com/v1"      # Default
   ANTHROPIC_API_BASE="https://api.anthropic.com/v1" # Default

   # Custom URLs (for proxies, local servers)
   LOCAL_LLM_URL="http://localhost:11434"            # Ollama
   LOCAL_LLM_URL="http://192.168.0.47:5000"          # Custom server
   ```

2. **Network Issues**:
   - Verify internet connectivity
   - Check firewall/proxy settings
   - Test with `curl` to same URL

3. **Provider Health Check**:
   ```bash
   # Check provider status via health endpoint
   curl http://localhost:8090/health/dependencies

   # Look for provider availability
   python -c "from faultmaven.infrastructure.llm.providers.registry import get_registry;
   print(get_registry().get_provider_status())"
   ```

4. **Local Server Issues**:
   - Ensure Ollama/vLLM server is running
   - Check server logs for errors
   - Verify model is loaded: `ollama list`

### Dependency Injection Issues

**Error**: `Service not available` or `Container not initialized`
**Fixes**:
1. Check container health: `container.health_check()`
2. Verify interface implementation in custom providers
3. Ensure provider is properly registered in schema
4. Reset container state: `container.reset()` (in tests)

## Implementation Summary

### Quick Provider Addition (80% of Cases)

**For OpenAI-compatible APIs** (Together AI, Perplexity, etc.):
1. ✅ Add to `PROVIDER_SCHEMA` using `OpenAIProvider` class
2. ✅ Users set environment variables
3. ✅ **Done** - Auto-discovery handles the rest

### Custom Provider Implementation (20% of Cases)

**For unique APIs** (Cohere, AI21, etc.):
1. ✅ Create a `BaseLLMProvider` subclass (`LABEL`, `_generate`)
2. ✅ Add to `PROVIDER_SCHEMA` with custom class
3. ✅ Update package imports
4. ✅ **Done** - Full system integration automatic

### System Benefits

- **Zero Configuration**: Providers auto-initialize from environment
- **Clean Architecture**: Interface-based design enables easy testing
- **Dependency Injection**: Automatic integration with DI container
- **Health Monitoring**: Real-time provider status and performance
- **Intelligent Fallback**: Automatic failover chains based on reliability
- **Zero Downtime**: New providers available immediately without restarts

### Migration Path

Existing FaultMaven installations automatically benefit from new providers:
1. Pull latest code with provider additions
2. Add environment variables for desired providers
3. Restart application
4. New providers immediately available in fallback chain

**Total Supported**: **9 providers out-of-the-box** + unlimited custom providers through the extensible registry system.
