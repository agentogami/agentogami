# Model Providers & Local Models

Every model request in Agentogami goes through one **Gateway** ([`agentogami/kernel/gateway/`](../agentogami/kernel/gateway)):

- **Zero hidden SDK retries:** Provider clients are initialized with `max_retries=0`. Every retry and fallback attempt is admitted against the budget ledger and recorded individually.
- **No secrets in YAML:** `deploy/<env>.yaml` files hold vault references (`{ secret: my_api_key }`), resolved from `AGENTOGAMI_SECRET_<UPPER_SNAKE>` environment variables (or your configured `SecretResolver`).
- **Separation of concerns:** `agent.yaml` declares *roles* (`main`, `summarizer`, `embedding`) pointing to `provider:model`, while `deploy/<env>.yaml` configures endpoints, wire protocols, context windows, and verified token prices.

---

## 1. Anthropic (Native `anthropic` Wire)

Supports adaptive thinking, effort levels (`low`, `medium`, `high`), and 1-hour prompt-cache markers:

```yaml
providers:
  anthropic:
    wire: anthropic
    base_url: https://api.anthropic.com
    api_key: { secret: anthropic_api_key }
    models:
      claude-opus-4-6:
        window: 200000
        max_output: 64000
        cache: "on"
        cache_checked: 2026-10-18
        prices: { currency: USD, input: 5000000, output: 25000000, cache_read: 500000, cache_write: 10000000 }
        price_source: "Anthropic API list pricing (micro-USD per 1M tokens)"
        price_date: 2026-11-06
      claude-sonnet-4-6:
        window: 1000000
        max_output: 4096
        prices: { currency: USD, input: 3000000, output: 15000000, cache_read: 300000, cache_write: 6000000 }
        price_source: "Anthropic API list pricing (micro-USD per 1M tokens)"
        price_date: 2026-11-06
```

*(Note: Prices are expressed in **micro-USD per 1,000,000 tokens** so all budget arithmetic uses exact integers with zero floating-point drift — e.g. \$3.00 / 1M tokens = `3000000`.)*

---

## 2. OpenAI & Compatible Gateways (`openai` Wire)

```yaml
providers:
  openai:
    wire: openai
    base_url: https://api.openai.com/v1
    api_key: { secret: openai_api_key }
    models:
      gpt-5.4:
        window: 200000
        max_output: 128000
        prices: { currency: USD, input: 2500000, output: 15000000, cache_read: 250000, cache_write: 2500000 }
        price_source: "OpenAI Standard list pricing"
        price_date: 2026-11-18
```

---

## 3. Single-Key OpenRouter Setup (Brain + Delivered Agents + Embeddings)

OpenRouter exposes both an Anthropic-compatible endpoint (`https://openrouter.ai/api`) and an OpenAI-compatible chat/embeddings endpoint (`https://openrouter.ai/api/v1`).

To run Studio, the Brain, the self-test judge, and RAG embeddings on **one** OpenRouter key, use the shipped [`clients/brain/deploy/presets/openrouter/prod.yaml`](../clients/brain/deploy/presets/openrouter/prod.yaml) preset by setting `AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter` and `OPENROUTER_API_KEY=sk-or-...` in `.env`.

---

## 4. Google Gemini (OpenAI-Compatible Endpoint or Native Adapter)

```yaml
providers:
  gemini:
    wire: openai
    base_url: https://generativelanguage.googleapis.com/v1beta/openai
    api_key: { secret: gemini_api_key }
    models:
      gemini-2.5-pro:
        window: 1000000
        max_output: 65536
        prices: { currency: USD, input: 1250000, output: 10000000, cache_read: 312500, cache_write: 1250000 }
        price_source: "Google AI Studio pricing"
        price_date: 2026-11-01
```

---

## 5. Free Local Models — Ollama, vLLM & LM Studio

> **Recommendation:** Local open-weight models (`qwen3:32b`, `llama3.3:70b`, `gemma3:27b`) work well for **delivered business agents** (`assist` and `act` profiles — FAQ support, read-only SQL analysts, approval-gated actions). For **the Brain** itself (`operator` profile, which writes Python tools, authors evaluation suites, and computes structured spec diffs), use a frontier model (Claude Opus/Sonnet 4.6 or GPT-5.4 directly or via OpenRouter).

Example `deploy/local.yaml` for a delivered agent running on local **Ollama**:

```yaml
environment: local
state:
  postgres_dsn: { secret: postgres_dsn }
providers:
  local:
    wire: openai
    base_url: http://127.0.0.1:11434/v1
    api_key: { secret: ollama_local_token }   # set AGENTOGAMI_SECRET_OLLAMA_LOCAL_TOKEN=ollama-local-placeholder
    models:
      qwen3:32b:
        window: 32768
        max_output: 4096
        cache: "off"
        prices: { currency: USD, input: 0, output: 0, cache_read: 0, cache_write: 0 }
        price_source: "Self-hosted local Ollama inference"
        price_date: 2026-12-01
```

Point your agent's `agent.yaml` to `local:qwen3:32b`:

```yaml
models:
  main: { model: "local:qwen3:32b", max_output_tokens: 2048 }
```

---

## 6. Regional Enterprise Routes — AWS Bedrock Mantle & Azure AI Foundry

For data-residency deployments where customer traffic must stay inside a single cloud region without modifying the tested `agent.yaml` spec hash, Agentogami supports direct regional Anthropic routes ([`agentogami/kernel/gateway/provider_routes.py`](../agentogami/kernel/gateway/provider_routes.py)):

- **Amazon Bedrock Mantle:** `https://bedrock-mantle.<region>.api.aws/anthropic` (cross-region `global.` profiles are refused; regional `anthropic.*` IDs are enforced via `deploy/<env>.route.yaml`).
- **Microsoft Azure AI Foundry:** `https://<resource>.services.ai.azure.com/anthropic` with operator-stated regional residency.

---

## Next Steps

- [Writing Governed Tools & Connecting via MCP](MCP-AND-TOOLS.md)
- [Deploying Single-Container Agent Appliances](SELF-HOSTING.md)
