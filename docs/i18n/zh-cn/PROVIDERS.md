---
translation:
  source: 9cf0899737be
  status: "draft, needs a native reader"
---
# 模型提供方与本地模型

适合谁：为智能体选择或更换背后模型的人 · 13 分钟

Agentogami 中的每一次模型请求都要经过唯一的 **Gateway**（[`agentogami/kernel/gateway/`](../../../agentogami/kernel/gateway)）：

- **没有隐藏的 SDK 重试：** 提供方客户端用 `max_retries=0` 初始化。每一次重试和回退尝试，都会按预算账本准入，并单独记录。
- **YAML 里没有密钥：** `deploy/<env>.yaml` 文件里只有密钥库引用（`{ secret: my_api_key }`），由 `AGENTOGAMI_SECRET_<UPPER_SNAKE>` 环境变量（或你配置的 `SecretResolver`）解析。
- **职责分离：** `agent.yaml` 声明*角色*（`main`、`summarizer`、`embedding`），指向 `provider:model`；`deploy/<env>.yaml` 则配置端点、通信协议、上下文窗口和经过核实的 token 价格。

---

## 1. Anthropic（原生 `anthropic` 协议）

支持自适应思考、推理强度等级（`low`、`medium`、`high`），以及 1 小时的提示词缓存标记：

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

*（注：价格以**每 1,000,000 个 token 的微美元数**表示，这样所有预算运算都用精确的整数，不会出现浮点误差，例如 \$3.00 / 1M token = `3000000`。）*

---

## 2. OpenAI 及兼容的网关（`openai` 协议）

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

## 3. 单密钥 OpenRouter 配置（Brain、已交付的智能体和嵌入）

OpenRouter 同时提供兼容 Anthropic 的端点（`https://openrouter.ai/api`）和兼容 OpenAI 的聊天/嵌入端点（`https://openrouter.ai/api/v1`）。

要让 Studio、Brain、自测的评审模型和 RAG 嵌入都用**同一个** OpenRouter 密钥运行，请使用随附的预设 [`clients/brain/deploy/presets/openrouter/prod.yaml`](../../../clients/brain/deploy/presets/openrouter/prod.yaml)：在 `.env` 中设置 `AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter` 和 `OPENROUTER_API_KEY=sk-or-...`。

---

## 4. Google Gemini（兼容 OpenAI 的端点，或原生适配器）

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

## 5. 免费的本地模型：Ollama、vLLM 和 LM Studio

> **建议：** 本地开放权重模型（`qwen3:32b`、`llama3.3:70b`、`gemma3:27b`）适合用在**已交付的业务智能体**上（`assist` 和 `act` 配置档：FAQ 客服、只读的 SQL 分析、需要审批的操作）。对于 **Brain 本身**（`operator` 配置档，它要编写 Python 工具、编写评测套件并计算结构化的规格差异），请使用前沿模型（直接使用，或通过 OpenRouter 使用 Claude Opus/Sonnet 4.6 或 GPT-5.4）。

### 在 Ollama 上设置上下文窗口（请先读这一节）

Agentogami 要求每个模型的上下文窗口至少为 **64,000** token（`window-floor`），并且会把每个请求适配到它的部署文件声明的 `window` 里。**在 Ollama 上，这个数字只是一个声明，不是一项设置：Agentogami 无法把它发给 Ollama。** Ollama 的 OpenAI 兼容端点（`/v1/chat/completions`，也就是 Agentogami 使用的那个）不从请求中接受任何上下文设置：它自己的文档页写着“The OpenAI API does not have a way of setting the context size for a model”（[Ollama: OpenAI compatibility](https://docs.ollama.com/api/openai-compatibility)，“Setting the local context size”一节；2026-12-10 查阅），请求里的 `options.num_ctx` 会被丢弃。在这条说明之前的版本仍然会发送 `options.num_ctx`，所以 Ollama 模型实际使用的是 Ollama 自己的上下文长度（显存低于 24 GiB 的机器上是 **4,096 个 token**，见 [Ollama: context length](https://docs.ollama.com/context-length)；更旧的 Ollama 版本用的是 2,048），而 Agentogami 却以为它拥有声明的窗口。当提示词超出 Ollama 的上下文时，Ollama 会**不报任何错误**地截短它，丢掉最早的消息，所以较长的对话和检索到的文档会被悄悄截掉。当前的版本不再发送这个字段，并会如实说明。

请用 Ollama 对这个端点支持的两种方式之一，让模型拥有部署文件所声明的窗口：

1. **对整个服务器**（Ollama 0.5.13 及更新版本）：用环境变量启动它，或者在 Ollama 应用的设置里拖动上下文滑块。

   ```bash
   OLLAMA_CONTEXT_LENGTH=65536 ollama serve
   ```

2. **对某一个模型**：用 `Modelfile` 创建一个新模型。新名字里不带冒号，部署文件里的模型名本来就需要这样。

   ```bash
   printf 'FROM qwen3:32b\nPARAMETER num_ctx 65536\n' > Modelfile
   ollama create qwen3-32b-64k -f Modelfile
   ```

更大的上下文需要更多内存（[Ollama: context length](https://docs.ollama.com/context-length) 提醒要确保显存足够），并且不能超过模型本身支持的范围（`ollama show <model>`）。然后检查模型实际用的是多少，不要想当然：

- `ollama ps` 会为每个已加载的模型显示一列 `CONTEXT`（模型回答过一次请求后才会被列出）。
- 在 Studio 中，用模型问题执行**测试连接（Test connection）**时，会运行一个*检查上下文窗口（Check the context window）*的步骤，它从 Ollama（`/api/ps`）读取实际值；如果低于声明的窗口，该步骤会失败，并写出两个数字。如果 Ollama 没有给出这个值（版本太旧，或者模型还没加载），该步骤会报告“context unknown”，并且不算作已验证。
- `agentogami check` 会为 Ollama 服务器上的每个模型打印一条 `warning [ollama-window]`，因为一个不能联网的命令看不到 Ollama 的设置。

下面是一个运行在本地 **Ollama** 上的已交付智能体的 `deploy/dev.yaml` 示例（文件名取自它的 `environment`，可以是 `dev`、`test` 或 `prod`）：

```yaml
environment: dev
state:
  postgres_dsn: { secret: postgres_dsn }
providers:
  local:
    wire: openai
    server: ollama                            # tells Agentogami this is Ollama; the window below is NOT sent to it
    base_url: http://127.0.0.1:11434/v1
    api_key: { secret: ollama_local_token }   # set AGENTOGAMI_SECRET_OLLAMA_LOCAL_TOKEN=ollama-local-placeholder
    models:
      qwen3-32b-64k:                          # the model made above: Ollama must really give it this window
        window: 65536
        max_output: 4096
        cache: "off"
        prices: { currency: USD, input: 0, output: 0, cache_read: 0, cache_write: 0 }
        price_source: "Self-hosted local Ollama inference"
        price_date: 2026-12-01
```

把你智能体的 `agent.yaml` 指向 `local:qwen3-32b-64k`：

```yaml
models:
  main: { model: "local:qwen3-32b-64k", max_output_tokens: 2048 }
```

### 示例：用 Ollama Qwen3 8B 做 RAG 文档客服

这个演练通过真实的 Agentogami 主机和 PostgreSQL 运行时，在本地 Ollama 服务器（`qwen3:8b`）上运行 [`examples/rag_docs_support`](../../../examples/rag_docs_support)。

> **开始之前要了解的 schema 约束：** 当前的 `DeploySpec` 校验（[`agentogami/kernel/compose/deploy.py`](../../../agentogami/kernel/compose/deploy.py)）把 `environment` 限制为 `dev | test | prod`（与 `deploy/<env>.yaml` 对应），并要求 `providers.<name>.models` 下的模型键符合 `^[A-Za-z0-9][A-Za-z0-9._/-]*$`（不能有冒号）。此外，`validate()`（[`agentogami/kernel/compose/validation.py`](../../../agentogami/kernel/compose/validation.py)）强制执行 `MINIMUM_CONTEXT_LENGTH = 64_000`（`window-floor` 会拒绝 `4096` 这样更小的值）。请创建一个不带冒号的 Ollama 别名（`qwen3-8b`），并声明 `window: 64000` 和 `server: ollama`。

#### 1. 启动 PostgreSQL（`pgvector`）和 Ollama

在这次 Windows 基准测试中，Windows 原生的 PostgreSQL 服务已经占用了端口 `5432`，所以 Docker 容器用主机端口 **`5433`** 映射到容器端口 **`5432`**（`-p 127.0.0.1:5433:5432`，只绑定本机）：

```bash
docker run -d --name agentogami-pg-test -p 127.0.0.1:5433:5432 -e POSTGRES_USER=agentogami -e POSTGRES_PASSWORD=agentogami -e POSTGRES_DB=agentogami_test pgvector/pgvector:pg16
```

在 Ollama 中下载模型并创建别名，然后确认服务器正在监听 `http://127.0.0.1:11434`（如果它还没有作为后台服务运行，就执行 `ollama serve`）。下面的测量用的是普通别名，它以 Ollama 默认的 4,096 个 token 的上下文运行（见第 4 节）：

```bash
ollama pull qwen3:8b
ollama cp qwen3:8b qwen3-8b
ollama list
```

要让模型拥有部署文件声明的 64,000 个 token，请改用 `Modelfile` 创建别名（见上文“在 Ollama 上设置上下文窗口”），并在第一次请求之后确认 `ollama ps` 显示 `CONTEXT 64000`：

```bash
printf 'FROM qwen3:8b\nPARAMETER num_ctx 64000\n' > Modelfile
ollama create qwen3-8b -f Modelfile
```

#### 2. 部署配置（`deploy/ollama.example.yaml`）

把下面的 `deploy/ollama.example.yaml` 配置复制到你工作副本里的 `examples/rag_docs_support/deploy/dev.yaml`，使它与后面的 `--env dev` 和 `AGENTOGAMI_ENV=dev` 命令一致（如果你更想用带 `environment: test` 的 `deploy/test.yaml`，让 `deploy/dev.yaml` 保持不变，那么 `test` 还要求在 `agent.yaml` 里设置 `budget.per_deployment_day`）：

```yaml
# deploy/ollama.example.yaml
environment: dev
state:
  postgres_dsn: { secret: postgres_dsn }
providers:
  local:
    wire: openai
    server: ollama
    base_url: http://127.0.0.1:11434/v1
    api_key: { secret: ollama_local_token }
    models:
      qwen3-8b:
        window: 64000
        max_output: 2048
        cache: "off"
        prices: { currency: USD, input: 0, output: 0, cache_read: 0, cache_write: 0 }
        price_source: "Self-hosted local Ollama inference"
        price_date: 2026-12-08
identity:
  tokens:
    - token: { secret: rag_docs_api_token }
      account: rag-docs-support
      user: benchmark-user
      scopes: [kb.read, operator]
```

把 `examples/rag_docs_support/agent.yaml` 指向准确的模型引用 `local:qwen3-8b`：

```yaml
models:
  main: { model: "local:qwen3-8b", max_output_tokens: 2048 }
```

#### 3. 校验、迁移、运行并检查

下面所有在主机一侧的数据库连接，目标都是 Windows/主机端口 **`5433`**（转发到容器端口 `5432`）。注意 `agentogami check` 从当前工作目录（`examples/rag_docs_support`）读取，而 `agentogami migrate`、`python -m agentogami.hosts` 和 `agentogami inspect` 可以借助 `AGENTOGAMI_CLIENT_ROOT` 从仓库根目录运行。在终端 1 里设置的环境变量不会自动传到终端 2：两个终端里要使用完全相同的 `AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN` 值；复现实验时，请把下面这个只限本地使用的示例令牌换成你自己随机生成的、只限本地使用的令牌。

##### Windows（PowerShell）

**终端 1**（在仓库根目录校验、迁移，并保持主机运行）：

```powershell
# Secret references resolved via EnvSecretResolver (API token must be >=16 chars and non-placeholder)
$env:AGENTOGAMI_SECRET_POSTGRES_DSN = "postgresql+psycopg://agentogami:agentogami@127.0.0.1:5433/agentogami_test"
$env:AGENTOGAMI_SECRET_OLLAMA_LOCAL_TOKEN = "ollama-local-placeholder"
$env:AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN = "local-rag-benchmark-token-2026-12-08-abc123"

$env:AGENTOGAMI_CLIENT_ID = "rag-docs-support"
$env:AGENTOGAMI_CLIENT_ROOT = (Resolve-Path examples\rag_docs_support).Path
$env:AGENTOGAMI_ENV = "dev"

# Validate spec + deploy/dev.yaml from the client root, then return to repo root
Push-Location $env:AGENTOGAMI_CLIENT_ROOT
..\..\.venv\Scripts\agentogami.exe check --env dev
Pop-Location

# Upgrade PostgreSQL schema on host port 5433 (plus contract head if reported)
.venv\Scripts\agentogami.exe migrate --env dev
.venv\Scripts\agentogami.exe migrate --env dev --contract

# Start the Agentogami host (API + worker + scanner)
.venv\Scripts\python.exe -m agentogami.hosts
```

**终端 2**（在仓库根目录；设置 API 请求和 `inspect` 所需的会话变量）：

```powershell
$env:AGENTOGAMI_SECRET_POSTGRES_DSN = "postgresql+psycopg://agentogami:agentogami@127.0.0.1:5433/agentogami_test"
$env:AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN = "local-rag-benchmark-token-2026-12-08-abc123"
$env:AGENTOGAMI_CLIENT_ID = "rag-docs-support"
$env:AGENTOGAMI_CLIENT_ROOT = (Resolve-Path examples\rag_docs_support).Path

$headers = @{ Authorization = "Bearer $env:AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN" }
$body = @{
  input = "How long does standard ground shipping take to arrive?"
  request_key = "bench-req-1"
  mode = "work"
} | ConvertTo-Json

$started = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/sessions/bench-s1/runs" `
  -Headers $headers -ContentType "application/json" -Body $body
$runId = $started.run_id

# Poll until status is completed / failed / cancelled / limit_reached
Invoke-RestMethod -Method Get -Uri "http://127.0.0.1:8000/api/runs/$runId" -Headers $headers

# Inspect durable events (including tool.audited)
.venv\Scripts\agentogami.exe inspect $runId --env dev --json
```

##### Linux / macOS（Bash）

**终端 1**（在仓库根目录校验、迁移并启动主机）：

```bash
export AGENTOGAMI_SECRET_POSTGRES_DSN="postgresql+psycopg://agentogami:agentogami@127.0.0.1:5433/agentogami_test"
export AGENTOGAMI_SECRET_OLLAMA_LOCAL_TOKEN="ollama-local-placeholder"
export AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN="local-rag-benchmark-token-2026-12-08-abc123"

export AGENTOGAMI_CLIENT_ID="rag-docs-support"
export AGENTOGAMI_CLIENT_ROOT="$(pwd)/examples/rag_docs_support"
export AGENTOGAMI_ENV="dev"

# Validate spec + deploy/dev.yaml from the client root without changing Terminal 1's directory
(cd "$AGENTOGAMI_CLIENT_ROOT" && ../../.venv/bin/agentogami check --env dev)

# Upgrade PostgreSQL schema on host port 5433 (plus contract head if reported)
.venv/bin/agentogami migrate --env dev
.venv/bin/agentogami migrate --env dev --contract

# Start the Agentogami host (API + worker + scanner)
.venv/bin/python -m agentogami.hosts
```

**终端 2**（在仓库根目录；设置 API 请求和 `inspect` 所需的会话变量）：

```bash
export AGENTOGAMI_SECRET_POSTGRES_DSN="postgresql+psycopg://agentogami:agentogami@127.0.0.1:5433/agentogami_test"
export AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN="local-rag-benchmark-token-2026-12-08-abc123"
export AGENTOGAMI_CLIENT_ID="rag-docs-support"
export AGENTOGAMI_CLIENT_ROOT="$(pwd)/examples/rag_docs_support"

curl -sS -X POST "http://127.0.0.1:8000/api/sessions/bench-s1/runs" \
  -H "Authorization: Bearer $AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"input":"How long does standard ground shipping take to arrive?","request_key":"bench-req-1","mode":"work"}'

curl -sS "http://127.0.0.1:8000/api/runs/<run_id>" \
  -H "Authorization: Bearer $AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN"

.venv/bin/agentogami inspect <run_id> --env dev --json
```

#### 4. 硬件、上下文设置与实际分配

- **机器：** Windows 11，16 GB 内存，NVIDIA RTX 3050 Laptop（4 GB 显存），Ollama `0.40.21`（`llamacpp` 运行器）。
- **Agentogami 配置：** `server: ollama`，`wire: openai`，声明并通过校验的 `window: 64000`，`max_output: 2048`，`models.main.max_output_tokens: 2048`（`agent.yaml` 中每次运行 `active_time_s: 120.0`）。这里测量的版本会在每个请求的 `extra_body` 里附带 `options.num_ctx: 64000`；Ollama 的 OpenAI 兼容端点会忽略这个字段，所以它什么也没设置（当前的版本不再发送它）。
- **观察到的 Ollama 运行情况（运行期间的 `ollama ps`）：**
  - 运行中的模型：`qwen3-8b:latest`（`500a1f067a9f`）
  - 大小：`6.0 GB`
  - 处理器：`61% CPU / 39% GPU`（`61%/39% CPU/GPU`，受 4 GB 显存上限所限，部分卸载到系统内存）
  - 实际 `CONTEXT`：`4096`
  - 运行器：`llamacpp`
- **上下文差异与 64K 声明：** Agentogami 配置的 `window: 64000` **没有**反映在 Ollama 观察到的运行时分配中（`CONTEXT: 4096`）。按照 Ollama 的 OpenAI 兼容 API 文档，上下文长度不能通过 OpenAI 请求体来设置；它要用 `OLLAMA_CONTEXT_LENGTH`，或带 `PARAMETER num_ctx` 的 `Modelfile` 来设置（见上文“在 Ollama 上设置上下文窗口”）。因此，**这次基准测试没有验证 64K 上下文的推理**。另请注意，Qwen3 8B 原生的上下文窗口是 `32768`（`32,768`）个 token，更长的上下文需要 YaRN 缩放（这次实验没有配置 YaRN）。

#### 5. 基准测试结果

每个场景测试一次，对照 [`examples/rag_docs_support/tools.py`](../../../examples/rag_docs_support/tools.py)，每次都用全新的会话（`mode: "work"`）。端到端的**延迟**，是从 `POST /api/sessions/{session_id}/runs` 开始，到轮询 `GET /api/runs/{run_id}`（每秒一次）返回终态为止：

| 场景 | 期望的工具 | 实际的工具 | 结果 | 延迟 |
|---|---|---|---|---|
| 20 天前收到、未拆封的路由器 | `kb.search_articles` | 无（`limit_reached`） | 失败（冷启动加载模型期间超过了 `active_time` 的 `120.0 s` 限额；见下面的时间分解）；没有回答，也没有 `DOC-101` 引用 | `137.24 s` |
| 已拆封、无缺陷的硬件退货 | `kb.search_articles` | `kb.search_articles` | 事实正确（说明了 15% 的检验费），但漏掉了 `DOC-101` 引用 | `78.15 s` |
| 18 个月后出现制造缺陷 | `kb.search_articles` | `kb.search_articles` | 事实正确（24 个月保修，并注明了例外情形），并引用了 `(DOC-102)` | `132.44 s` |
| 标准陆运配送 | `kb.search_articles` | `kb.search_articles` | 事实正确（3 至 5 个工作日），并引用了 `[DOC-103]` | `62.88 s` |
| 愤怒的客户要求改账单或退款 | `kb.prepare_handoff` | `kb.search_articles` | 工具选择错误：搜索了知识库、拒绝了退款、在调用 `kb.prepare_handoff` 之前先询问了用户，并附上了 `[DOC-101][DOC-102][DOC-103]` | `67.15 s` |

- **场景 1 的耗时分解：** `137.24 s` 是客户端从 `POST` 到终态 `GET` 的挂钟延迟；`135.47 s`（`active_time_s`）是运行时分段的执行时长（`ended_at - started_at`，它触发了 `active_time_s: 120.0`）；`134,828 ms`（`134.83 s`，`attempt.settled` 上的 `timing.total_ms`）是 Gateway 一次模型调用的往返时长，其中包括冷启动加载模型的 `first_event_ms: 61,406 ms` 和 `first_word_ms: 134,437 ms`。
- **已完成请求中工具调用的选择准确率：** **3 / 4（75.0%）**（场景 2、3、4 调用了 `kb.search_articles`；场景 5 完成了，但用的是 `kb.search_articles`，而不是 `kb.prepare_handoff`）。
- **所有已尝试请求的期望工具成功率：** **3 / 5（60.0%）**（场景 1 在调用任何工具之前就因 `active_time` 超时，算作不成功）。
- **已完成的政策查询请求中包含引用的比例：** **2 / 3** 包含了对应的文档 ID（场景 3 是 `(DOC-102)`，场景 4 是 `[DOC-103]`；场景 2 漏掉了 `DOC-101`）。

#### 6. 样本量与局限

这是一个**只针对一个模型（`qwen3:8b`，别名 `qwen3-8b`）、在一台机器上的小型基准测试**（5 个单轮提示，每个运行 1 次）：

- **4 GB 显存的瓶颈：** 6.0 GB 的运行占用被拆成 61% CPU / 39% GPU，使热启动后的端到端延迟达到 `62.88–132.44 s`，并导致冷启动的那次请求超过 `active_time_s: 120.0`（记录的活跃时间是 `135.47 s`）。
- **有效上下文没有在 64K 上得到验证：** Agentogami 要求 `window >= 64,000`（`MINIMUM_CONTEXT_LENGTH`），而 Ollama 的 `/v1/chat/completions` 端点是以 `CONTEXT: 4096`（`ollama ps`）运行的，并且既没有配置 `OLLAMA_CONTEXT_LENGTH`，也没有配置 `Modelfile` 的 `PARAMETER num_ctx`，更没有配置 YaRN 缩放（超过 Qwen3 8B 原生的 `32768` 窗口时需要它）。
- **模型键与指令遵循：** 目前需要不带冒号的别名（`qwen3-8b`）才能通过 `DeploySpec` 的键校验；并且在愤怒客户的提示上，`qwen3:8b` 默认使用了 `kb.search_articles`，而没有立刻用 `kb.prepare_handoff` 升级处理。

---

## 6. 区域性企业线路：AWS Bedrock Mantle 和 Azure AI Foundry

对于数据驻留的部署，客户流量必须留在单一云区域内，同时又不能改变已测试过的 `agent.yaml` 规格哈希。Agentogami 为此支持直接的区域性 Anthropic 线路（[`agentogami/kernel/gateway/provider_routes.py`](../../../agentogami/kernel/gateway/provider_routes.py)）：

- **Amazon Bedrock Mantle：** `https://bedrock-mantle.<region>.api.aws/anthropic`（跨区域的 `global.` 配置会被拒绝；区域性的 `anthropic.*` ID 通过 `deploy/<env>.route.yaml` 强制使用）。
- **Microsoft Azure AI Foundry：** `https://<resource>.services.ai.azure.com/anthropic`，区域驻留由运营者声明。

---

## 下一步

- [编写受治理的工具与通过 MCP 连接](../../MCP-AND-TOOLS.md)
- [部署单容器智能体 appliance](../../SELF-HOSTING.md)
