---
translation:
  source: dccc93480af9
  status: "draft, needs a native reader"
---
# 快速开始

适合谁：任何想在自己机器上运行 Agentogami 的人 · 阅读约 3 分钟，运行约 2 分钟

在两分钟之内，在本机运行 **Agentogami Studio**、常驻的 **Brain**、**PostgreSQL（`pgvector`）**、**OCR** 和 **上线部署器（Go live deployer）**；或者搭建一个可以离线工作的 Python 与 TypeScript 开发环境。

---

## 方案一：一个 OpenRouter 密钥（最快）

如果你有 [OpenRouter](https://openrouter.ai) 的 API 密钥，只用**一个密钥**就能运行整个平台：Brain 使用 Claude Opus / Sonnet，GPT-5.4 作为备用模型，知识库向量使用 `baai/bge-m3`（1024 维）：

```bash
git clone https://github.com/agentogami/agentogami.git
cd agentogami
cp .env.example .env
```

编辑 `.env`，设置：

```dotenv
AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter
OPENROUTER_API_KEY=sk-or-v1-...
```

启动服务：

```bash
docker compose up -d --wait
```

Compose 会拉取现成的镜像（`ghcr.io/agentogami/agentogami`）；如果无法拉取，就从你的副本构建。`--wait` 会在 Studio 开始应答之后才返回，不会更早。

打开 **http://127.0.0.1:8080**，用 `.env` 中的 `STUDIO_ACCESS_TOKEN` 登录（默认值为 `agm-local-dev-token`）。

- **8080 端口已被占用？** 在 `.env` 中设置 `STUDIO_PORT`（例如 `STUDIO_PORT=8090`），再运行一次 `docker compose up -d --wait`，然后打开那个端口。
- **改过代码？** 加上 `--build`：`docker compose up --build -d --wait` 会构建你的副本，而不是使用已发布的镜像。
- **固定某个版本：** 在 `.env` 中把 `AGENTOGAMI_VERSION` 设为版本号（例如 `0.2.0`，对应标签为 `v0.2.0` 的发布版）。不设置的话，运行的是 `latest`，也就是最新的 `main`。要更新，运行 `docker compose pull`，然后运行 `docker compose up -d --wait`。

### 上线（Go live）

服务栈包含上线部署器（`golive` 服务）。当你在 Studio 中对一个构建好的智能体点击 **上线（Go live）**，部署器会把它作为自己的一组容器在这台机器上启动，Studio 会显示它的聊天页面，例如 `http://127.0.0.1:8100/chat`。每个上线的智能体会取 8100 到 8199 之间（`AGENTOGAMI_GOLIVE_PORTS`）的下一个空闲端口，并且只绑定 `127.0.0.1`。上线的智能体使用本服务器的模型密钥（来自 `.env`，或者在 Studio 的**运营者区域**中设置），停止服务栈（`docker compose down`）之后，它仍会继续运行。要停止它，在 Studio 中点击 **停止（Stop）**。

部署器挂载了 Docker 套接字，因此它可以在这台机器上启动和停止容器。[自托管](SELF-HOSTING.md#在-docker-compose-中上线)一页说明了它用这个套接字做什么、把什么保存在哪里，以及如何在不使用它的情况下运行。

---

## 方案二：直接使用 Anthropic 和 OpenAI 的密钥（默认的 `prod` 预设）

在 `.env` 中保留 `AGENTOGAMI_ENV=prod`，并加入各提供方的密钥：

```dotenv
AGENTOGAMI_ENV=prod
ANTHROPIC_API_KEY=sk-ant-...
OPENAI_API_KEY=sk-...          # optional fallback & judge models
OPENROUTER_API_KEY=sk-or-...   # used when ingesting PDF/web documents into pgvector
```

```bash
docker compose up -d --wait
```

---

## 方案三：隔离的代码沙箱

默认情况下，[`docker-compose.yml`](../../../docker-compose.yml) 以非特权用户（`uid 10001`）运行 `app`，并且**不**挂载 `/var/run/docker.sock`。

当你希望 Brain 在隔离的同级容器中（`--network none`、`--read-only`、`--cap-drop ALL`、`--pull=never`）执行不可信的 Python，或者验证新生成的自定义工具时，请叠加 [`docker-compose.sandbox.yml`](../../../docker-compose.sandbox.yml)：

```bash
# 1. Pre-pull the pinned sandbox runtime digest once on the host
docker pull python:3.12-slim@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e

# 2. Start Studio & Brain with isolated sandbox execution enabled
DOCKER_GID=$(stat -c '%g' /var/run/docker.sock) \
  docker compose -f docker-compose.yml -f docker-compose.sandbox.yml up -d --wait
```

---

## 方案四：开发环境与离线测试套件

Agentogami 的测试套件会阻止所有非回环地址的网络流量（`tests/conftest.py`），并使用确定性的脚本化模型替身，因此你可以**完全离线**地开发和运行测试，API 花费为 \$0。

### 前提条件
- **Python 3.12 及以上**
- **Node.js 20 / 22 及以上**（用于 Studio 的 `ui/`）
- **带 `pgvector` 的 PostgreSQL 16**（`@pytest.mark.postgres` 标记的状态与 RAG 测试需要它）

### 安装并验证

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

### 从命令行验证一个示例智能体

```bash
# Static validation of an example agent spec against its deployment config
cd examples/assist_minimal
../../.venv/bin/agentogami check --env dev
```

---

## 下一步

- [你的第一个智能体](../../FIRST-AGENT.md)：`agentogami new`、`dev` 和 `run`。
- [使用你的智能体](../../USE-YOUR-AGENT.md)：聊天页面、网站组件、API 和 MCP。
- [模型提供方与本地模型](../../PROVIDERS.md)：其他模型，以及用 Ollama 运行的本地模型。
- [自托管](../../SELF-HOSTING.md)：生产环境设置和单容器的 appliance。
- [架构与治理不变量](../../ARCHITECTURE.md)：设计所遵守的规则。
