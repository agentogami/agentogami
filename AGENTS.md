# Agentogami: Instructions for Coding Agents

Every coding agent and contributor working in this repository follows these rules.

## What This Is

Agentogami builds and runs governed AI agents. A resident AI engineer (`clients/brain/`, built on `agentogami.api`) interviews the user in conversation, designs an agent, builds it, evaluates it against a quality gate, and takes it live. The governed kernel (`agentogami/kernel/`) runs on PydanticAI; `agentogami/hosts/` provides the HTTP host, background worker, and deployer; `ui/` is Studio (React); `sdk/` is the TypeScript client; `deploy/appliance/` packages any built agent into a single container.

Build the smallest clean solution that works, verify with focused offline tests, and preserve every invariant below.

## Setup & Verification Commands

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -e ".[kernel,service,mysql]" --group dev
.venv/bin/python -m pip install --no-deps -e clients/brain
npm --prefix ui ci        # when working on Studio or packages/brand
```

| Check | Command |
|---|---|
| Focused tests | `AGENTOGAMI_TEST_DATABASE_URL=postgresql+psycopg://…/<name>_test .venv/bin/python -m pytest <paths>` (PostgreSQL 16 + `pgvector`; DB name must end in `_test`) |
| Import boundaries | `.venv/bin/lint-imports` (contracts in `.importlinter`) |
| Single Alembic head | `.venv/bin/alembic heads` |
| Studio build & design system | `npm --prefix ui run build && npm --prefix ui run check:design-system` |
| Generated wire contracts | `.venv/bin/python scripts/gen_wire_types.py --check` |
| Compiled brain AgentSpec | `.venv/bin/python tests/kernel/compose/brain_client_writer.py --check` |

- **Offline tests only:** `tests/conftest.py` blocks all non-loopback network calls; models use scripted fakes (`agentogami/testing/`).
- **Attack tests for guards:** Every guard, permission, or approval change must test that the forbidden action is refused and recorded—not just the happy path.
- **Regression tests:** Every bug fix includes a test that fails without the fix. Never delete, skip, or weaken a test to get green.

## Architectural Invariants

1. **Gates are set only by verified human events.** Confirmations and rejections come only from authenticated HTTP routes handling the user's request—never from a model, tool, or helper.
2. **The brain never writes machine truth.** Build results, test outcomes, quality scores, live status, and spend are recorded by the engine from actual execution.
3. **Confirmations bind to a SHA-256 content hash** of what was shown; if content changes, confirmation no longer applies.
4. **Secrets are vault references (`SecretRef`).** Specs, prompts, logs, events, and exports never hold raw secret values.
5. **Model calls go only through the gateway; tool calls go only through dispatch.** Provider SDK clients run with `max_retries=0`; the gateway owns admission, retries, and fallbacks. Dispatch classifies, authorizes, budgets, and records every tool call.
6. **Approvals are dispatch's own durable rows.** Writes require current authorization, an exact-argument approval, budget admission, and a committed intent in one transaction. Uncertain writes are never blindly replayed.
7. **Each state table has a single writer module** (checked by `tests/kernel/state/`).
8. **Provider quirks stay inside `agentogami/kernel/gateway/`.** No other module imports provider SDKs; errors are classified structurally, never by fragile substring matching outside the gateway.
9. **Agents are configuration plus domain tools.** Never fork the engine for one agent; `agentogami` never imports `brain`.
10. **Public contracts are versioned** (`agentogami/contracts.py`, `agentogami.api`, HTTP wire). Add fields with defaults; breaking changes require a major version bump.
11. **Every normative default is documented in `docs/REFERENCE-PARAMETERS.md`** (`OBSERVED`, `PROPOSED`, or `NET-NEW`), enforced by `tests/test_config_conformance.py`.
12. **Migrations are forward-only** with a single Alembic head and no downgrade scripts.

## PydanticAI Rules

- Never replace `request_context.model` in a hook; never use `FallbackModel` (gateway owns retries/fallbacks).
- Never use `requires_approval=True` or `ApprovalRequiredToolset` (they defer before dispatch's hook); dispatch raises `ApprovalRequired` itself and refuses `ToolApproved(override_args=…)`.
- Outside `agentogami/testing`, only `compose` builds agents: do not call `Agent.override`, `from_spec`, `from_file`, or `iter` with `model`/`toolsets`/`capabilities`, and do not enable `instrument=`, `defer_loading`, native provider tools, output functions, or MCP sampling. Use `MCPToolset` for MCP.
- Server code never calls `run_sync` or `asyncio.run` and never blocks the event loop. Never slice message history (`messages[-10:]` splits tool calls from results; `kernel/context` fits history).
- Design tokens only in `ui/` and `packages/brand/`—no raw hex/RGB/Tailwind palette classes (`npm --prefix ui run check:design-system`).

## Third-Party Code & Dependencies

- Never copy GPL, LGPL, or AGPL code. Permissive dependencies only (MIT, BSD, Apache-2.0, MPL), pinned to exact versions in `pyproject.toml`.
- Code adapted from permissive open-source projects carries `# Ported from <repo>@<commit> <path>:<symbol>` ("with changes" when modified), retains any license header, and is listed in `THIRD_PARTY_NOTICES.md`.
