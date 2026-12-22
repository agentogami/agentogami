---
translation:
  source: 43283e94a90d
  status: "draft, needs a native reader"
---
# 架构与治理不变量

适合谁：需要系统全貌的贡献者和审阅者 · 7 分钟

Agentogami 把**对话式智能体工程**（由常驻的 Brain 完成，位于 [`clients/brain/`](../../../clients/brain)）和**确定性的运行时治理**（由 [`agentogami/kernel/`](../../../agentogami/kernel) 与 [`agentogami/hosts/`](../../../agentogami/hosts) 强制执行）分开。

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

## 写操作的审批与幂等执行流程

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

## 辅助智能体（委派）

辅助智能体（helper）是由父运行通过 `delegate` 工具启动的子运行。[智能体在这里如何工作](../../HOW-AN-AGENT-WORKS.md)展示了它在一轮对话中的位置。本节给出规则。

**声明辅助智能体。** 智能体在 `agent.yaml` 的 `capabilities.delegation.helpers` 下列出它的辅助智能体（每个包含名称、描述和指令），并设置 `limits.max_depth: 1`。它不需要自己写子规格或限额。引擎会从父规格派生出每个子规格，并用哈希固定下来（`agentogami/hosts/designed_delegation.py`）。组合规则 `designed-helpers` 会拒绝手动设置了 `allowed_specs`、`max_concurrent`、`sublimit` 或 `timeout_s` 的规格（`agentogami/kernel/compose/validation.py`）。

**辅助智能体会收到什么。**

- 一段文字，即这次调用的 `input` 参数，放在一个没有历史记录的新会话里（`agentogami/kernel/runtime/children.py`）。
- 父运行的模型、策略和预算币种，以及“用一份简短报告回复”的指令。
- 只有知识库检索、网页和商店这几类能力，并且只有其中的读取工具。辅助智能体没有技能、MCP 服务器、记忆、任务或代码执行，也没有自己的辅助智能体（`limits.max_depth: 0`）。`create_schedule`、`set_auto_resume`、`memory_write` 和 `memory_edit` 在每个子运行里都被禁用（`agentogami/capabilities/delegation/scope.py`）。
- 与父运行是同一个用户，使用同一个 Gateway 和同一个 Dispatch。辅助智能体的模型调用会被准入并记录，工具调用也和其他运行一样要经过授权。

**返回什么。** 父运行的 `delegate` 调用会等待辅助智能体，并得到一份回执：辅助智能体的运行 id、状态、输出、已有的部分输出、触及的限额，以及尚未解决的操作（`agentogami/kernel/runtime/children.py` 中的 `child_outcome`）。回复会在 2,000 个 token 处截断。这份回执属于不受信任的文本，它会像网页内容一样，放在 `<untrusted_tool_result>` 块里进入父运行的下一次请求（`agentogami/kernel/dispatch/children.py`、`agentogami/kernel/context/tail.py`）。辅助智能体只读，所以它建议的任何改动都是父运行的一次新调用，这次调用和其他调用一样要经过 Dispatch 和策略。

**深度与限额。**

- 深度为 1。深度为 0 的父运行可以启动辅助智能体，辅助智能体不能再启动（`agentogami/kernel/dispatch/children.py`、`agentogami/capabilities/delegation/scope.py`）。
- 同一个父运行最多同时有 3 个辅助智能体分配额处于打开状态（`agentogami/kernel/budget/children.py` 中的 `allocate_child`）。`delegate` 工具是顺序执行的，所以实际上父运行同一时刻只有一个辅助智能体。
- 每个辅助智能体最多获得父运行限额的 30%：模型请求、工具调用、活跃时间、拒绝次数和支出。下限是 3 次模型请求和 1 次工具调用。这些数值不会超过整个运行树剩余的量，并且会留出一次模型请求给父运行自己的回答。辅助智能体拿到的永远不会超过它自己的规格所允许的。
- 父运行保留其预算的 10% 作为储备。辅助智能体启动时，它的支出会从父运行的额度中预留出来。如果这笔预留会动用储备，调用就会以 `limit_reached(budget)` 停止（`agentogami/kernel/budget/children.py`）。
- 辅助智能体的截止时间不会晚于父运行的。
- 取消一个运行会取消它的整棵运行树，包括辅助智能体（`agentogami/kernel/runtime/lifecycle.py` 中的 `cancel`）。
- 这些数值都是 [REFERENCE-PARAMETERS.md](../../REFERENCE-PARAMETERS.md) 中的条目。

**深度搜索。** `deep_search` 工具是一个固定的、只带网页工具的辅助智能体。它只在 `dev` 部署的 `research` 配置档（profile）中可用（`agentogami/hosts/deep_search.py`）。它返回一份带来源的报告，引擎只接受来源确实被该辅助智能体的运行引用过的报告。它的结果同样是不受信任的文本。

---

## 强制执行的包边界（`.importlinter`）

[`.importlinter`](../../../.importlinter) 在每次 CI 运行时检查 22 条架构契约：

1. **`agentogami.contracts` 和 `agentogami.api`：** 带版本的叶子契约（golden 文件和语义化版本检查在 `tests/contracts/` 中）。不导入任何运行时内部模块、任何 Web 框架和任何模型提供方 SDK。
2. **`agentogami.kernel`：** 在 PydanticAI 上组合 `AgentSpec` 和 `DeploySpec`（`compose`）、适配上下文（`context`）、准入并路由模型请求（`gateway`）、对工具分类并授权（`dispatch`、`policy`、`budget`），以及持久化状态（`state`、`events`）。**只有 `agentogami.kernel.gateway` 可以导入提供方 SDK（`anthropic`、`openai`、`google`）。**
3. **`agentogami.capabilities` 和 `agentogami.adapters`：** pgvector 加 BM25 词法的混合检索（含波斯语和阿拉伯语规范化，以及可选的 Tesseract/PDFium OCR）、隔离的 Docker 代码沙箱、受保护的出站 HTTP/SQL/MCP 适配器，以及密钥库的密钥解析器。
4. **`agentogami.hosts`：** 一个 ASGI 主机、后台 worker、质量自测运行器、单容器的 appliance 管理进程，以及 `/v1`、`/mcp` 和 widget 交付渠道。
5. **`clients/brain`：** 常驻的 AI 工程师包，严格建立在 `agentogami.api` 之上。**根包 `agentogami` 从不导入 `brain`。**

---

## 12 条核心工程不变量

1. **关卡只由经过验证的人工 HTTP 事件来设置：** 模型、工具、MCP 客户端和辅助智能体都不能把自己的工作标记为已确认或已批准。
2. **Brain 从不写入机器事实：** 构建状态、自测通过率、上线状态和 token 支出，都由引擎根据实际运行的结果记录。
3. **确认与 SHA-256 内容哈希绑定：** 提案或工具参数哪怕只改动一个字节，之前的批准就作废。
4. **密钥是密钥库引用：** 提示词、规格、日志、事件和导出内容里只有 `{secret: name}`，没有原始凭据。
5. **唯一的咽喉点：** 每次模型调用都经过 **Gateway**，每次工具调用都经过 **Dispatch**。
6. **原子的写入准入与零盲目重放：** 写操作只有在授权有效、批准未过期且对应确切参数、预算已预留、持久意图已提交时才会执行。结果不明时，运行会停下，而不是盲目重放。
7. **一张表，一个写入者：** 每张数据库表只有一个所属的写入模块，由 `tests/kernel/state/` 中的 AST 摘要锁定来保证。
8. **提供方的怪癖留在 Gateway 内部：** 错误按结构分类，在 Gateway 之外绝不靠脆弱的子串匹配。
9. **智能体 = 配置 + 领域工具：** 不为某个用例去分叉引擎，行为由预设和 `agent.yaml` 定义。
10. **带版本的公开契约：** 新增字段要带默认值，破坏性的协议或契约改动会让 `tests/test_contract_semver.py` 失败。
11. **每个默认值都能追溯到 [REFERENCE-PARAMETERS.md](../../REFERENCE-PARAMETERS.md)：** 标为 `OBSERVED`、`PROPOSED` 或 `NET-NEW`，并由 `tests/test_config_conformance.py` 校验。
12. **迁移只向前：** 只有一个线性的 Alembic head（用 `alembic heads` 检查），没有 `downgrade` 脚本，只做向后兼容的增量 DDL，以便零停机回滚。

## 下一步

- [智能体在这里如何工作](../../HOW-AN-AGENT-WORKS.md)：一轮对话，逐步讲解。
- [参考参数](../../REFERENCE-PARAMETERS.md)：每个默认值和限额。
- [CONTRIBUTING.md](../../../CONTRIBUTING.md)：如何在这些规则下修改代码。
