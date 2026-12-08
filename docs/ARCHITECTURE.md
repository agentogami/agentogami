# Agentogami Architecture & Governance Invariants

Agentogami separates **conversational agent engineering** (handled by the resident Brain in [`clients/brain/`](../clients/brain)) from **deterministic runtime governance** (enforced by [`agentogami/kernel/`](../agentogami/kernel) and [`agentogami/hosts/`](../agentogami/hosts)).

```mermaid
flowchart TB
    subgraph Surface["User & Developer Surfaces"]
        UI["Studio Web UI (ui/)"]
        API["OpenAI-Compatible /v1 API"]
        MCP["Streamable HTTP /mcp (Claude, Cursor, VS Code)"]
        SDK["TypeScript SDK (sdk/typescript/)"]
    end

    subgraph Host["Host Layer (agentogami/hosts/)"]
        HTTP["FastAPI HTTP / SSE Host & Auth"]
        EVAL["Self-Test Runner & Calibrated Judge"]
        APP["Appliance & Go-Live Deployer"]
    end

    subgraph Clients["Agents on One Engine (Never Forked)"]
        BRAIN["The Brain (clients/brain/ — Operator Profile)"]
        AGENT["Delivered Business Agents (agent.yaml + tools/)"]
    end

    subgraph Kernel["Governed Kernel (agentogami/kernel/ on PydanticAI)"]
        COMP["Compose & Context Fitting"]
        GW["Model Gateway (Budget Hold, max_retries=0, Fallback, Cache)"]
        DISP["Tool Dispatch (Scopes, Hash-Bound Human Approvals, Durable Intents)"]
        STATE["Single-Writer State & Outbox Events"]
    end

    subgraph Infra["Backing Services & Capabilities"]
        PG[("PostgreSQL 16 + pgvector")]
        SBX["Isolated Sibling Sandbox (--network none)"]
        EXT["Providers (Anthropic, OpenAI, OpenRouter, Local, Bedrock, Foundry)"]
    end

    Surface --> Host
    Host --> Clients
    Clients --> COMP
    COMP --> GW
    COMP --> DISP
    GW --> EXT
    DISP --> SBX
    GW --> STATE
    DISP --> STATE
    STATE --> PG
```

---

## Write Approval & Idempotent Execution Lifecycle

```mermaid
sequenceDiagram
    participant U as Human Reviewer (Studio)
    participant H as HTTP Host
    participant D as Kernel Dispatch
    participant DB as PostgreSQL (Single-Writer)
    participant T as External Destination Tool

    Note over D,DB: 1. Model proposes WRITE_RECONCILABLE tool call
    D->>DB: Persist pending approval row + SHA-256 hash of exact shown args
    D-->>H: Run pauses (status = waiting_approval)
    U->>H: Clicks Approve (authenticated HTTP POST with content hash)
    H->>DB: Record verified user_confirmed event (never callable by LLM/MCP)
    D->>DB: Re-verify current auth + exact arg hash + budget hold + durable intent
    D->>T: Execute write with deterministic idempotency_key
    alt Uncertain network timeout / crash
        D->>T: Reconcile via lookup_outcome(idempotency_key) — never blind replay
    end
    D->>DB: Commit receipt & settle budget
```

---

## Enforced Package Boundaries (`.importlinter`)

[`.importlinter`](../.importlinter) checks 22 architectural contracts across all 1,065+ modules on every CI run:

1. **`agentogami.contracts` & `agentogami.api`:** Versioned leaf contracts (goldens + semver checks in `tests/contracts/`). Imports zero runtime internals, zero web frameworks, and zero provider SDKs.
2. **`agentogami.kernel`:** Composes `AgentSpec` + `DeploySpec` on PydanticAI (`compose`), fits context (`context`), admits and routes model requests (`gateway`), classifies and authorizes tools (`dispatch`, `policy`, `budget`), and persists state (`state`, `events`). **Only `agentogami.kernel.gateway` may import provider SDKs (`anthropic`, `openai`, `google`).**
3. **`agentogami.capabilities` & `agentogami.adapters`:** Hybrid pgvector + BM25 lexical retrieval (with Persian/Arabic normalization and optional Tesseract/PDFium OCR), isolated Docker code sandbox, guarded egress HTTP/SQL/MCP adapters, and vault secret resolvers.
4. **`agentogami.hosts`:** One ASGI host, background worker, quality self-test runner, single-container appliance supervisor, and `/v1` + `/mcp` + widget delivery channels.
5. **`clients/brain`:** Resident AI engineer package built strictly on top of `agentogami.api`. **The root `agentogami` package never imports `brain`.**

---

## The 12 Core Engineering Invariants

1. **Gates are set only by verified human HTTP events:** Neither a model, a tool, an MCP client, nor a helper can mark its own work confirmed or approved.
2. **The Brain never writes machine truth:** Build status, self-test pass rates, live status, and token spend are recorded by the engine from what actually ran.
3. **Confirmations bind to a SHA-256 content hash:** If a proposal or tool argument changes by a single byte, prior approval is void.
4. **Secrets are vault references:** Prompts, specs, logs, events, and exports carry `{secret: name}`, never raw credentials.
5. **Single chokepoints:** Every model call traverses the **Gateway**; every tool call traverses **Dispatch**.
6. **Atomic write admission & zero blind replay:** A write executes only with current authorization, an unexpired exact-argument approval, a budget hold, and a committed durable intent. An unknown outcome halts the run rather than replaying blindly.
7. **One table, one writer:** Every database table has a single owning writer module, enforced by AST digest pins in `tests/kernel/state/`.
8. **Provider quirks stay inside the Gateway:** Errors are classified structurally, never by fragile substring matching outside the gateway.
9. **Agents are configuration + domain tools:** Never fork the engine for a use case; presets and `agent.yaml` define behavior.
10. **Versioned public contracts:** Additive fields carry defaults; breaking wire/contract changes fail `tests/test_contract_semver.py`.
11. **Every default traces to [REFERENCE-PARAMETERS.md](REFERENCE-PARAMETERS.md):** Labeled `OBSERVED`, `PROPOSED`, or `NET-NEW` and verified by `tests/test_config_conformance.py`.
12. **Forward-only migrations:** Single linear Alembic head (`0065`), no `downgrade` scripts, backward-compatible additive DDL for zero-downtime rollbacks.
