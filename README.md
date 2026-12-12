<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/lockup-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/lockup-light.svg">
    <img alt="Agentogami" src="docs/assets/lockup-light.svg" height="54">
  </picture>
</p>

<p align="center">
  <strong>Fold an idea into a governed AI agent.</strong><br>
  A resident AI engineer designs, tests, and ships your agent in conversation — on a deterministic kernel where every model call, tool call, secret, and human approval is governed by construction.
</p>

<p align="center">
  <a href="https://github.com/agentogami/agentogami/actions/workflows/ci.yml"><img src="https://github.com/agentogami/agentogami/actions/workflows/ci.yml/badge.svg" alt="CI Status"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache_2.0-blue.svg" alt="Apache 2.0 License"></a>
  <a href="docs/MCP-AND-TOOLS.md"><img src="https://img.shields.io/badge/MCP-Streamable_HTTP-04CCC8.svg" alt="MCP Compatible"></a>
  <a href="docs/ARCHITECTURE.md"><img src="https://img.shields.io/badge/Offline_Tests-25%2C700%2B-31D189.svg" alt="25,700+ Offline Tests"></a>
  <a href="https://agentogami.com"><img src="https://img.shields.io/badge/Website-agentogami.com-8667DB.svg" alt="agentogami.com"></a>
</p>

<p align="center">
  <strong>English</strong> ·
  <a href="docs/i18n/README.zh-CN.md">简体中文</a> ·
  <a href="docs/i18n/README.ja.md">日本語</a> ·
  <a href="docs/i18n/README.ko.md">한국어</a> ·
  <a href="docs/i18n/README.es.md">Español</a> ·
  <a href="docs/i18n/README.de.md">Deutsch</a> ·
  <a href="docs/i18n/README.ar.md">العربية</a>
</p>

---

## See Agentogami Studio in Action

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/studio-design-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/studio-design-light.png">
    <img alt="Agentogami Studio — Conversational design, 9/9 golden self-tests passed, and one-click Go Live approval" src="docs/assets/studio-design-dark.png" width="100%">
  </picture>
</p>

<details>
<summary><strong>View Live Agent Delivery Channels (Chat Page, Website Widget, OpenAI API &amp; MCP)</strong></summary>
<br>
<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/studio-live-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/studio-live-light.png">
    <img alt="Agentogami Studio — Live agent delivery channels and package export" src="docs/assets/studio-live-dark.png" width="100%">
  </picture>
</p>
</details>

---

## Why Agentogami — How It Is Different

Origami starts from one uncut square sheet: every form comes from deliberate, inspectable folds. Most AI tools force a bad trade-off between **fragile drag-and-drop node graphs** and **ungoverned code agents**. Agentogami solves both:

| Capability | Drag-and-Drop Node Builders *(Dify / Langflow / n8n)* | DIY Agent Frameworks *(Raw SDKs)* | **Agentogami** |
|---|---|---|---|
| **How you build** | Wire 30–50 brittle nodes & JSON mappers by hand | Write boilerplate orchestration & UI from scratch | **Brief a resident AI engineer (*the Brain*) in plain words**; it interviews you, writes typed tools, and outputs `agent.yaml` |
| **Pre-launch testing** | Manual chat spot-checks | DIY eval scripts | **Built-in golden self-tests & calibrated judge** scored against your quality bar before go-live |
| **Write safety** | Prompt instructions or basic webhooks | Custom middleware per app | **SHA-256 hash-bound human approvals** in Dispatch; models & MCP callers can never self-approve |
| **Secrets & keys** | Often visible in node configs or logs | `.env` sprawl | **Vault references (`{secret: name}`)** everywhere — prompts, specs, logs, and exports never hold raw values |
| **Cost & retry control** | Hidden SDK retries & surprise bills | Per-SDK configuration | **Single-chokepoint Model Gateway** (`max_retries=0` on SDKs, pre-call budget holds, deterministic fallback) |
| **Delivery channels** | Proprietary API or iframe | Build your own server | **OpenAI-compatible `/v1` + Streamable HTTP `/mcp` + Web Chat + Widget + Single-Container Appliance** |

---

## Architecture at a Glance

```mermaid
flowchart LR
    UI["Studio UI · /v1 API · /mcp"] --> HOST["HTTP & Worker Host"]
    HOST --> BRAIN["The Brain (Designs & Tests Agents)"]
    HOST --> AGENT["Live Business Agents (agent.yaml + tools/)"]
    BRAIN --> KERNEL
    AGENT --> KERNEL
    subgraph KERNEL["Governed Kernel (PydanticAI — Never Forked)"]
        GW["Model Gateway\n(Budget Holds · Retries · Cache)"]
        DP["Tool Dispatch\n(Scopes · SHA-256 Human Approvals · Idempotency)"]
    end
    GW --> LLM["Anthropic · OpenAI · OpenRouter · Gemini · Ollama"]
    DP --> CAP["pgvector + BM25 RAG · OCR · Isolated Docker Sandbox"]
    KERNEL --> PG[("PostgreSQL 16 + pgvector\n(One Writer per Table)")]
```

---

## 2-Minute Quickstart (Docker Compose)

```bash
git clone https://github.com/agentogami/agentogami.git
cd agentogami
cp .env.example .env
```

Choose **either** a single OpenRouter key **or** direct provider keys in `.env`:

- **Single-Key Mode (Fastest):** Set `AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter` and `OPENROUTER_API_KEY=sk-or-...`
- **Direct Provider Mode:** Keep `AGENTOGAMI_ENV=prod` and set `ANTHROPIC_API_KEY=sk-ant-...` *(plus optional `OPENAI_API_KEY` and `OPENROUTER_API_KEY`)*

Start PostgreSQL (`pgvector`), migrations, OCR, the Brain, and Studio:

```bash
docker compose up --build -d
```

Open **http://127.0.0.1:8080** and sign in with `STUDIO_ACCESS_TOKEN` (default `agm-local-dev-token`).

> **Want isolated container code execution for the Brain?** Pre-pull the pinned Python digest and layer [`docker-compose.sandbox.yml`](docker-compose.sandbox.yml) — see [docs/QUICKSTART.md](docs/QUICKSTART.md).

---

## Plug Any Agent Into Claude Code, Claude Desktop & Cursor (MCP)

Every live Agentogami agent with `mcp: true` exposes a governed **Streamable HTTP MCP server** at `POST /mcp` (`ask`, `get_run`, `agent://card`) alongside its OpenAI-compatible `/v1/chat/completions` endpoint — and MCP callers can **never** bypass human write approvals:

```bash
# Claude Code CLI
claude mcp add --transport http my-agent https://your-agent.example.com/mcp \
  --header "Authorization: Bearer ${AGENT_API_KEY}"
```

```json
// Cursor (.cursor/mcp.json) or VS Code (.vscode/mcp.json)
{
  "mcpServers": {
    "my-agent": {
      "url": "https://your-agent.example.com/mcp",
      "headers": { "Authorization": "Bearer YOUR_AGENT_API_KEY" }
    }
  }
}
```

---

## Runnable Examples (`examples/`)

| Example | Profile | What It Demonstrates |
|---|---|---|
| [`examples/rag_docs_support/`](examples/rag_docs_support) | `assist` | Citation-grounded policy/docs support agent with structured human handoff escalation. |
| [`examples/sql_readonly_analyst/`](examples/sql_readonly_analyst) | `assist` | Governed read-only SQL revenue analyst enforcing single-statement `SELECT`/`WITH` and row caps. |
| [`examples/refund_approval_desk/`](examples/refund_approval_desk) | `act` | Instant order lookups paired with **SHA-256 hash-bound human supervisor approval** + idempotent refund execution. |
| [`examples/assist_minimal/`](examples/assist_minimal) | `assist` | Minimal 20-line read-only agent & typed `@tool` contract. |
| [`examples/approved_action/`](examples/approved_action) | `act` | Minimal reconcilable write tool with `not_requester: true` approval separation. |

---

## Documentation

- **[Quickstart & Offline Developer Setup](docs/QUICKSTART.md)** — 1-key OpenRouter, Docker sandbox, and running the 25,700+ offline test suite for \$0.
- **[Model Providers & Local Ollama](docs/PROVIDERS.md)** — Anthropic, OpenAI, OpenRouter, Gemini, local Ollama/vLLM, AWS Bedrock Mantle, and Azure AI Foundry.
- **[Writing Governed Tools & MCP Integration](docs/MCP-AND-TOOLS.md)** — `@tool(ToolSpec(...))`, hash-bound write approvals, MCP, and OpenAI SDK usage.
- **[Self-Hosting & Single-Container Appliances](docs/SELF-HOSTING.md)** — Production hardening and packaging an agent with [`deploy/appliance/`](deploy/appliance/README.md).
- **[Architecture & 12 Safety Invariants](docs/ARCHITECTURE.md)** — Kernel boundaries, sequence diagrams, and single-writer state.
- **[How an Agent Works Here](docs/HOW-AN-AGENT-WORKS.md)** — One turn step by step, the context layers, helpers, waiting runs, approvals, and the test behind each guarantee.
- **[Normative Reference Parameters](docs/REFERENCE-PARAMETERS.md)** — Provenance of every timeout, retry, and limit in the codebase.

---

## Contributing & Community

Contributions are welcome — from new connectors and example agents to **Studio UI translations** (`ui/src/i18n/messages/`, with full RTL support already built in!).

- Read [CONTRIBUTING.md](CONTRIBUTING.md), [AGENTS.md](AGENTS.md), [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md), and [SECURITY.md](SECURITY.md).
- Browse open [`good first issue`](https://github.com/agentogami/agentogami/labels/good%20first%20issue) tickets or start a thread in [GitHub Discussions](https://github.com/agentogami/agentogami/discussions).

## License

Licensed under the [Apache License 2.0](LICENSE) (see also [NOTICE](NOTICE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)).
"Agentogami" and the Agentogami origami marks are trademarks of Alex Mofidi and are not granted under the Apache-2.0 license.
