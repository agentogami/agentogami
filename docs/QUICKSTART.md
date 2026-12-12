# Quickstart Guide

Get **Agentogami Studio**, the resident **Brain**, **PostgreSQL (`pgvector`)**, and **OCR** running locally in under two minutes, or set up an offline Python + TypeScript development workspace.

---

## Option 1 — Single-Key Quickstart via OpenRouter (Fastest)

If you have an [OpenRouter](https://openrouter.ai) API key, you can run the entire platform (Claude Opus / Sonnet for the Brain, GPT-5.4 fallback, and `baai/bge-m3` 1024-dim knowledge embeddings) with **one key**:

```bash
git clone https://github.com/agentogami/agentogami.git
cd agentogami
cp .env.example .env
```

Edit `.env` and set:

```dotenv
AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter
OPENROUTER_API_KEY=sk-or-v1-...
```

Start the stack:

```bash
docker compose up --build -d
```

Open **http://127.0.0.1:8080** and sign in with `STUDIO_ACCESS_TOKEN` from `.env` (default `agm-local-dev-token`).

---

## Option 2 — Direct Anthropic + OpenAI Keys (Default `prod` Preset)

Keep `AGENTOGAMI_ENV=prod` in `.env` and add your direct provider keys:

```dotenv
AGENTOGAMI_ENV=prod
ANTHROPIC_API_KEY=sk-ant-...
OPENAI_API_KEY=sk-...          # optional fallback & judge models
OPENROUTER_API_KEY=sk-or-...   # used when ingesting PDF/web documents into pgvector
```

```bash
docker compose up --build -d
```

---

## Option 3 — Enable Isolated Sibling-Container Code Sandbox

By default, [`docker-compose.yml`](../docker-compose.yml) runs `app` as an unprivileged user (`uid 10001`) **without** mounting `/var/run/docker.sock`.

When you want the Brain to execute untrusted Python or verify newly generated custom tools inside isolated sibling containers (`--network none`, `--read-only`, `--cap-drop ALL`, `--pull=never`), layer [`docker-compose.sandbox.yml`](../docker-compose.sandbox.yml):

```bash
# 1. Pre-pull the pinned sandbox runtime digest once on the host
docker pull python:3.12-slim@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e

# 2. Start Studio & Brain with isolated sandbox execution enabled
DOCKER_GID=$(stat -c '%g' /var/run/docker.sock) \
  docker compose -f docker-compose.yml -f docker-compose.sandbox.yml up --build -d
```

---

## Option 4 — Local Developer Setup & 100% Offline Test Suite

Agentogami's test suite blocks all non-loopback network traffic (`tests/conftest.py`) and uses deterministic scripted model fakes, so you can develop and run tests **completely offline with \$0 in API spend**.

### Prerequisites
- **Python 3.12+**
- **Node.js 20+ / 22+** (for Studio `ui/`)
- **PostgreSQL 16 with `pgvector`** (required for `@pytest.mark.postgres` state & RAG tests)

### Install & Verify

```bash
# 1. Start a disposable local pgvector test database (optional if you already run Postgres 16 + pgvector)
docker run -d --name agentogami-pg-test \
  -p 127.0.0.1:5432:5432 \
  -e POSTGRES_USER=agentogami \
  -e POSTGRES_PASSWORD=agentogami \
  -e POSTGRES_DB=agentogami_test \
  pgvector/pgvector:pg16

# 2. Create virtualenv and install exact pinned dependencies
python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade "pip>=25.1"
.venv/bin/python -m pip install -e ".[kernel,service,mysql]" --group dev
.venv/bin/python -m pip install --no-deps -e clients/brain

# 3. Verify architecture boundaries, single Alembic head, and generated wire schemas
.venv/bin/lint-imports
.venv/bin/alembic heads
.venv/bin/python scripts/gen_wire_types.py --check
.venv/bin/python scripts/gen_agentspec_schema.py --check

# 4. Run offline tests (database name must end in `_test`)
export AGENTOGAMI_TEST_DATABASE_URL="postgresql+psycopg://agentogami:agentogami@127.0.0.1:5432/agentogami_test"
.venv/bin/python -m pytest tests/conformance tests/contracts -q

# 5. Build Studio and run the design-system & WCAG contrast checks
npm --prefix ui ci
npm --prefix ui run build
npm --prefix ui run check:design-system
```

### Validate & Run an Example Agent via CLI

```bash
# Static validation of an example agent spec against its deployment config
cd examples/assist_minimal
../../.venv/bin/agentogami check --env dev
```

---

## Next Steps

- [Your First Agent: `agentogami new`, `dev` and `run`](FIRST-AGENT.md)
- [Model Providers & Local Ollama Setup](PROVIDERS.md)
- [Writing Governed Tools & Connecting Claude / Cursor via MCP](MCP-AND-TOOLS.md)
- [Deploying Single-Container Agent Appliances](SELF-HOSTING.md)
- [Architecture & Governance Invariants](ARCHITECTURE.md)
