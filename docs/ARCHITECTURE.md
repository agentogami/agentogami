# Agentogami Architecture & Governance Invariants

Agentogami separates **creative agent design** (handled conversationally by `clients/brain/`) from **deterministic runtime governance** (enforced by `agentogami/kernel/` and `agentogami/hosts/`).

```mermaid
flowchart LR
    U["User / Visitor"] --> S["Studio (ui/) & Channels"]
    S --> H["HTTP Host (agentogami/hosts/)"]
    H --> K["Governed Kernel (agentogami/kernel/)"]
    K --> GW["Model Gateway (Admission, Retries, Cache)"]
    K --> DP["Tool Dispatch (Policy, Approvals, Budgets)"]
    GW --> P["Providers (Anthropic, OpenAI, OpenRouter, Local)"]
    DP --> T["Capabilities & Domain Tools"]
    K --> DB[("PostgreSQL 16 + pgvector")]
```

## Layer Boundaries

`.importlinter` enforces strict one-way boundaries across packages:

1. **`agentogami.contracts` & `agentogami.api`:** Versioned public types, errors, and client surface. Never imports runtime internals or `brain`.
2. **`agentogami.kernel`:** Composes agents on PydanticAI (`compose`), fits context (`context`), admits and routes model requests (`gateway`), authorizes and executes tools (`dispatch`, `policy`, `budget`), and persists state (`state`, `events`). Only `agentogami.kernel.gateway` may import provider SDKs (`anthropic`, `openai`).
3. **`agentogami.capabilities` & `agentogami.adapters`:** Pluggable knowledge retrieval, memory, sandboxed code execution, HTTP/SQL/MCP connectors, and secret resolvers.
4. **`agentogami.hosts`:** FastAPI HTTP host, worker loops, quality self-test runner, and single-container appliance supervisor.
5. **`clients/brain`:** First-party resident AI engineer package built strictly on `agentogami.api` and registered host service entry points (`agentogami.services`).

## Core Safety Invariants

1. **Verified Human Gates Only:** User confirmations and write approvals originate solely from authenticated HTTP routes handling a human action. Neither a model, a tool, nor a background helper can mark its own proposal confirmed or approved.
2. **Content-Hash Binding:** Every confirmation or approval binds to the SHA-256 digest of the exact payload shown. Any modification invalidates prior approval.
3. **Engine-Owned Machine Truth:** Build status, evaluation scores, live deployment state, and token spend are written exclusively by the engine from observed execution, never from LLM output.
4. **Vault Secret References:** Agent specs (`agent.yaml`), deployment configs (`deploy/<env>.yaml`), prompts, logs, and exported bundles hold `SecretRef` identifiers (`{secret: name}`), resolved only at the transport boundary.
5. **Gateway & Dispatch Exclusivity:**
   - Provider SDK clients are constructed with `max_retries=0`; the gateway owns every admission hold, retry, and fallback attempt.
   - Tool execution always runs inside dispatch's outermost guard; uncertain write outcomes halt the run rather than replaying blindly.
6. **Single-Writer State & Forward-Only Migrations:** Each state table in `agentogami/kernel/state/tables.py` has one owning writer module (enforced by AST scan tests), and Alembic migrations only move forward with a single head so rollbacks never require schema downgrades.
