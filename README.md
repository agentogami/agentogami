<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/lockup-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/lockup-light.svg">
    <img alt="Agentogami" src="docs/assets/lockup-light.svg" height="52">
  </picture>
</p>

<p align="center">
  <strong>Fold an idea into a governed AI agent.</strong><br>
  A resident AI engineer designs, builds, tests, and ships your agent in conversation — on an engine where every model call, tool call, secret, and approval is governed by construction.
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache_2.0-blue.svg" alt="Apache 2.0 License"></a>
  <a href="docs/ARCHITECTURE.md"><img src="https://img.shields.io/badge/Architecture-Governed_Kernel-04CCC8.svg" alt="Architecture"></a>
</p>

---

<p align="right">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/crane-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/crane-light.svg">
    <img alt="Agentogami paper crane" src="docs/assets/crane-light.svg" width="84" align="right">
  </picture>
</p>

## Why Agentogami

Origami starts from one uncut square sheet: every form comes from deliberate, reversible folds. Agentogami works the same way:

- **One engine, never forked:** Every agent is configuration (`agent.yaml` + `deploy/<env>.yaml`) plus domain tools on top of one governed kernel.
- **Resident AI engineer (*the brain*):** Instead of wiring brittle node graphs by hand, describe your business and attach your documents or APIs in **Studio**. The brain interviews you, writes domain tools, builds a draft, evaluates it against a golden test set, and hands you a confirmable spec diff before anything goes live.
- **Safety by architecture, not prompt wishes:** Prompts can design freely because the engine enforces hard invariants underneath:
  1. **No self-approval:** Confirmations and write approvals come only from verified user HTTP requests bound to a SHA-256 content hash of what was shown.
  2. **Engine-recorded truth:** Build results, test scores, live status, and token spend are recorded by the runtime from what actually executed, never from model claims.
  3. **Vault-only secrets:** Specs, prompts, logs, events, and exports carry secret references (`{secret: name}`), never raw keys.
  4. **Single-chokepoint execution:** Every model call passes through the **gateway** (admission, zero hidden SDK retries, explicit fallback chains, prompt-cache control); every tool call passes through **dispatch** (effect classification, authorization, budget holds, durable write intents).

---

## What Is Inside

| Component | Path | Purpose |
|---|---|---|
| **Kernel** | [`agentogami/kernel/`](agentogami/kernel) | Governed runtime on [PydanticAI](https://ai.pydantic.dev): gateway, dispatch, policy/approvals, budgets, context fitting, forward-only PostgreSQL + pgvector state. |
| **Hosts** | [`agentogami/hosts/`](agentogami/hosts) | HTTP server, background worker, self-test runner, single-container appliance supervisor, MCP & widget channels. |
| **Capabilities** | [`agentogami/capabilities/`](agentogami/capabilities) | Hybrid knowledge retrieval (pgvector + lexical + optional OCR), memory, isolated code sandbox, credentials, quality evaluation. |
| **The Brain** | [`clients/brain/`](clients/brain) | Resident AI engineer built as a standard client package on `agentogami.api`. |
| **Studio** | [`ui/`](ui) | React web workspace: converse with the brain, inspect runs/metrics, review approvals, and take agents live. |
| **Brand Kit** | [`packages/brand/`](packages/brand) | Design tokens, folded-`a` logo mark, crane illustration, and motion primitives. |
| **TypeScript SDK** | [`sdk/typescript/`](sdk/typescript) | Typed client for the Agentogami HTTP API. |
| **Self-Hosting** | [`deploy/`](deploy) | Root `docker-compose.yml` for Studio + Brain, plus [`deploy/appliance/`](deploy/appliance) to package any built agent into a single self-contained container. |
| **Examples** | [`examples/`](examples) | Minimal read-only (`assist_minimal`) and approval-gated write (`approved_action`) agents. |

---

## Quick Start — Run Studio & Brain Locally (Docker Compose)

1. Copy `.env.example` to `.env` and add at least your Anthropic API key (plus OpenAI for fallback and OpenRouter for knowledge embeddings if desired):
   ```bash
   cp .env.example .env
   ```
2. Start PostgreSQL (`pgvector`), database migrations, the Agentogami host serving the Brain, OCR, and Studio:
   ```bash
   docker compose up --build -d
   ```
3. Open **http://127.0.0.1:8080** and sign in with the local dev token from `.env` (default `agm-local-dev-token`).

Out of the box, Agentogami supports **Anthropic**, **OpenAI**, and **OpenRouter**, as well as any OpenAI-compatible endpoint or local model server (`ollama` / `vllm`) configured in `deploy/<env>.yaml`.

---

## Development & Offline Test Suite

Requirements: Python 3.12+, Node 20+, PostgreSQL 16 with `pgvector` (for `@pytest.mark.postgres` tests).

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade "pip>=25.1"
.venv/bin/python -m pip install -e ".[kernel,service,mysql]" --group dev
.venv/bin/python -m pip install --no-deps -e clients/brain

# Check module boundaries, single Alembic head, and generated wire contracts
.venv/bin/lint-imports
.venv/bin/alembic heads
.venv/bin/python scripts/gen_wire_types.py --check

# Run tests (100% offline: non-loopback network calls are blocked; models use scripted fakes)
export AGENTOGAMI_TEST_DATABASE_URL="postgresql+psycopg://agentogami:agentogami@127.0.0.1:5432/agentogami_test"
.venv/bin/python -m pytest tests -q

# Build Studio and check design-system contrast & token rules
npm --prefix ui ci
npm --prefix ui run build
npm --prefix ui run check:design-system
```

---

## Documentation & Community

- [Architecture & Safety Invariants](docs/ARCHITECTURE.md)
- [Normative Reference Parameters](docs/REFERENCE-PARAMETERS.md)
- [Single-Container Agent Appliance](deploy/appliance/README.md)
- [Instructions for Coding Agents](AGENTS.md)
- [Contributing Guide](CONTRIBUTING.md) · [Code of Conduct](CODE_OF_CONDUCT.md) · [Security Policy](SECURITY.md)

## License

Licensed under the [Apache License 2.0](LICENSE) (see also [NOTICE](NOTICE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)).
"Agentogami" and the Agentogami origami marks are trademarks of Alex Mofidi and are not granted under the Apache-2.0 license.
