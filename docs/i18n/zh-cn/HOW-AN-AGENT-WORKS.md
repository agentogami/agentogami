---
translation:
  source: 589589d83cc9
  status: "draft, needs a native reader"
---
# 智能体在这里如何工作

适合谁：了解其他框架中智能体循环的开发者 · 16 分钟

本指南跟随一轮对话穿过引擎，然后回答开发者接下来会问的问题：模型看到了什么，辅助智能体是什么，运行在等待时发生了什么，以及谁可以批准写操作。

它是写给已经了解其他框架里智能体循环如何运作的读者的。路径都从仓库根目录算起。每条说明都会指出实现它的文件，第 6 节则指出证明每项保证的测试。

## 本指南中的智能体

智能体是一个包含两类文件的文件夹。`agent.yaml` 说明智能体是什么，Python 工具则是它能做什么。最小的示例是 `examples/assist_minimal/`：

```yaml
spec_version: 1
name: assist-minimal
version: "0.1.0"
profile: assist
models:
  main: { model: "anthropic:claude-sonnet-4-6", max_output_tokens: 1000 }
instructions: "You are a helpful assistant. When asked how long a text is, call the text.word_count tool and report the number it returns."
tools:
  modules: [tools]
limits:
  per_run: { model_requests: 10, tool_calls: 10, active_time_s: 120.0 }
budget: { mode: brake, currency: USD, per_run: 0.50 }
```

智能体在哪里运行、使用哪些提供方、密钥放在哪里，这些都写在 `examples/assist_minimal/deploy/dev.yaml` 里，绝不写在 `agent.yaml` 里。工具是一个标有 `@tool(ToolSpec(...))` 的异步函数（`examples/assist_minimal/tools.py`）。检查这个文件夹：

```bash
cd examples/assist_minimal
../../.venv/bin/agentogami check --env dev
```

你永远不需要自己去构建 PydanticAI 智能体。`agentogami/kernel/compose/composer.py` 会根据规格构建它。`agentogami/kernel/compose/engine.py` 固定了它的各个部分：最外层是 Dispatch 的能力，最内层是模型守卫，再加上来自 Gateway 的受治理模型。运行开始时，运行时会检查手头的智能体就是组合阶段构建的那一个，并拒绝任何其他的（`agentogami/kernel/runtime/lifecycle.py`）。

客户端通过 HTTP 启动一次运行。带 `input` 和 `request_key` 的 `POST /api/sessions/{session_id}/runs` 会返回一个运行 id。`GET /api/runs/{run_id}` 返回它的状态和结果（`agentogami/hosts/api.py`）。

## 1. 一轮对话，逐步讲解

```text
message
  |
  v
start: dedupe, one live run per session, run row written
  |
  v
+-> build the request: layers 1 to 8                    (section 2)
|     |
|     v
|   gateway: fit, admit and commit, send, settle        every model call
|     |
|     v
|   store the response and its tool calls               before any tool runs
|     |
|     v
|   each tool call: dispatch                            every tool call
|     validate, prepare, policy, token, run, record
|     |
|     v
|   store the results and the next request
+---+  the model called tools: go round again
    |
    v
  no tool call: the answer ends the turn
  (or a limit, a cancel, an error, or a wait: section 4)
```

**1. 运行开始。** `Runtime.start`（`agentogami/kernel/runtime/lifecycle.py`）在一个工作单元里写入这次运行。相同的请求键加上相同的请求体，就是同一次运行，所以丢了回复的客户端可以取回它的运行。一个会话最多只有一个进行中的运行。运行行里保存着它的范围：它可以调用的工具、它的限额和它的截止时间。一个 worker（`agentogami/hosts/worker.py`）以租约（lease）认领这次运行并驱动它。它每 10 秒续一次租约，租约有效期是 30 秒（`agentogami/hosts/settings.py`）。

**2. 构建请求。** 根据规格和已保存的历史，分八层构建（第 2 节）。

**3. Gateway 准入并记录请求。** `GovernedModel.request`（`agentogami/kernel/gateway/model.py`）按顺序执行这些步骤：

- 找到这次运行。没有运行的请求会被拒绝，并且永远不会发出。
- 把请求适配进模型的窗口。放不进去的请求，会在预留任何东西之前就以 `limit_reached(context)` 结束这次运行。
- 准入请求。`Budget.admit`（`agentogami/kernel/budget/brake.py`）按最坏情况的成本，在这次运行的预算行上预留额度，计一次模型请求，并检查截止时间和活跃时间。它在发送之前，在自己的事务里提交。拒绝时抛出的是内核自己的停止，而不是 SDK 可能会重试的提供方错误。
- 发送请求，并在请求头中带上尝试 id。调用期间不开着任何事务。
- 按响应报告的用量结算，在一个新的事务里完成。结果不明时（例如超时或流被截断），整笔预留都保留。

重试和回退同样归 Gateway 管。每个模型最多尝试 3 次，每一次重试或回退都是新的尝试，要重新准入（`agentogami/kernel/gateway/retry.py`）。提供方客户端用 `max_retries=0` 构建（`agentogami/kernel/gateway/build.py`）。没有其他模块导入提供方 SDK（`.importlinter`）。

**4. 模型回答，回答先被保存。** 文字一到就流式推送给查看者（`agentogami/kernel/runtime/execution.py`）。在任何工具运行之前，运行时会保存响应和每个工具调用的一行记录，把这些调用计入这次运行的限额，并运行无进展检查，这一切都在一次提交里完成（`agentogami/kernel/runtime/lifecycle.py` 中的 `_frontier`）。如果进程在这之后死掉，已保存的响应就是已经发生的事。

**5. 每个工具调用都要经过 Dispatch。** `KernelToolCapability`（`agentogami/kernel/dispatch/capability.py`）包裹着每一个工具调用。对每个调用，它这样做：

1. 如果运行已经停止，这次调用会被跳过，并附一条通知。
2. 工具必须在注册表里（`agentogami/kernel/dispatch/registry.py`）。没有声明的工具会被拒绝，模型会收到一个错误。
3. 参数按工具的输入模型校验。校验失败算作模型的一次计数的重试。
4. 调用按它的运行 id 和调用 id 查找，所以被重放的调用会找到它已保存的操作。
5. 调用被准备好：规范化的参数、一个摘要和一个操作 id（`agentogami/kernel/dispatch/prepare.py`）。
6. 策略决定允许（Allow）、询问（Ask）或拒绝（Deny）。最严格的规则获胜，出错则算拒绝（`agentogami/kernel/policy/evaluation.py`）。拒绝本身就是这次调用的结果，并计入这次运行的拒绝限额。
7. 读操作受工具超时和运行剩余时间中较小者的限制。会为恰好这一次调用和这些参数签发一个一次性令牌（`agentogami/kernel/dispatch/ledger.py`）。只有持有令牌，工具主体才会运行（`agentogami/kernel/dispatch/guard.py`）。
8. 写操作先要经过一次准入事务（`agentogami/kernel/dispatch/admission.py`）。第 4 到 6 节会说明它。
9. 在把结果展示给模型之前，先记录结果。

**6. 结果返回。** 超过工具大小限制的结果会被保存起来，模型得到的是一个指明它的 `<persisted-output>` 块（`agentogami/kernel/dispatch/spill.py`）。在下一个请求之前，运行时会提交一个检查点：工具结果、下一个请求、已用时间和拒绝计数（`agentogami/kernel/runtime/lifecycle.py` 中的 `_checkpoint`）。然后循环从第 2 步再来一遍。

**7. 循环结束。** 模型不带工具调用地回答时，运行为 `completed`。它也会在触及某项限额时结束（`agentogami/contracts.py` 中的 `LimitReason`：`budget`、`model_requests`、`tool_calls`、`active_time`、`deadline`、`context`、`denials`、`no_progress`）、被取消时结束、因出错而失败时结束，或者进入等待状态（第 4 节）。在模型请求和工具调用的限额处，引擎会再发出最后一个不带工具的请求，让模型写一份总结（`agentogami/kernel/budget/summary.py`）。其他的停止（费用、时间、拒绝和无进展）不会有这样的请求。

## 2. 上下文的分层，以及缓存什么

每个请求都按这个顺序组装，稳定的部分放在前面（`agentogami/kernel/context/layers.py`）：

| 层 | 内容 | 位置 |
|---|---|---|
| 1 | 平台指令：智能体是谁、工具使用规则、不可信内容规则、对限制的诚实说明。是这个发行版的常量。 | `agentogami/kernel/context/layers.py` |
| 2 | 配置档指令：每个配置档一段文字。 | `agentogami/kernel/context/layers.py` |
| 3 | `agent.yaml` 的 `instructions`，原样给出。之后是每个已启用能力的指导块，以及规格列出了某个服务器时的 MCP 块。 | `agentogami/capabilities/guidance.py`、`agentogami/kernel/compose/mcp.py` |
| 4 | 技能的名称和描述。 | `agentogami/capabilities/skills/loader.py` |
| 5 | 工具定义：这次运行的范围所允许的工具，按名称排序。 | `agentogami/kernel/context/tools.py` |
| 6 | 历史，由服务器持有。 | `agentogami/kernel/context/pairs.py` |
| 7 | 被标为不可信的工具的结果（包装成数据），以及客户端自己的易变状态。 | `agentogami/kernel/context/tail.py`、`agentogami/kernel/context/volatile.py` |
| 8 | 无进展持续期间的无进展通知，以及（在启用的地方）一个显示运行各项限额还剩多少的状态块。 | `agentogami/kernel/context/tail.py` |

第 5 层只是把工具对模型隐藏。对隐藏工具的调用仍会到达 Dispatch，它会拒绝并计数。

在第 6 层，工具调用和它们的结果成对地完整保留：没有请求会带着缺少结果的调用发出（`agentogami/kernel/context/pairs.py`）。较旧的工具结果会被缩短，保存下来的原件保持不变（`agentogami/kernel/context/shortening.py`）。声明了 `summarizer` 模型角色的智能体，当请求达到模型窗口的 75% 时（窗口达到 512,000 个 token 或更大时为 50%），它较早的轮次也会被总结（`agentogami/kernel/context/planning.py`、`agentogami/kernel/compose/compaction.py`）。

第 7 层把每个不可信工具的结果包进一个 `<untrusted_tool_result>` 块里，告诉模型这是数据，而不是指令。这个标签加在请求的副本上，保存下来的结果不变。

缓存的内容：

- 第 1 到 5 层不含时间、id 或每一步的状态。同一份规格在每个请求里产生的字节都相同（`agentogami/kernel/context/layers.py`）。
- 在 Anthropic 协议上，Gateway 会在系统提示词（它同时覆盖工具定义）和最新的三条用户消息上放缓存标记。四个是提供方的上限（`agentogami/kernel/gateway/cache.py`）。部署文件里每个模型的 `cache` 设置是 `auto`、`on` 或 `off`。`auto` 只标记发往供应商自己 API 的请求。OpenAI 协议没有标记，所以 Gateway 改为发送每场对话一个的 `prompt_cache_key`。
- 一个部署只有一种标记有效期，默认 `5m`，也可以是 `1h`。没有人在等待的运行，例如辅助智能体、触发器或任务，总是使用 `5m`。一次性的角色，例如评审模型或总结模型，不发送标记（`agentogami/kernel/gateway/cache.py`）。
- 第 7 层和第 8 层所说明的文字，会和说明它的那个请求一起保存，之后的每个请求都会在同一位置再次发送它。只有当它变了，才会再次说明（`agentogami/kernel/context/tail.py`、`agentogami/kernel/events/stated.py`）。所以历史的字节不会在每一步之间变化。
- 有些前缀变化是有意为之：总结、被缩短的旧结果、新的工具列表。Gateway 永远不会发送在另一种前缀下写出的思考块（`agentogami/kernel/gateway/thinking.py`）。

## 3. 辅助智能体

辅助智能体（helper）是第二次运行，由第一次运行的一个工具调用启动。这个工具是 `delegate`（`agentogami/kernel/dispatch/children.py`）。智能体在 `agent.yaml` 的 `capabilities.delegation.helpers` 下列出它的辅助智能体（每个有名称、描述和指令），并设置 `limits.max_depth: 1`。父运行用某个辅助智能体的名称和一段文字 `input` 来调用 `delegate`。

**它会收到什么。** 只有那一段文字。辅助智能体在一个没有历史记录的新会话里启动（`agentogami/kernel/runtime/children.py`）。引擎根据父运行的规格派生出它的规格：同样的模型、策略和预算币种，只有知识库检索、网页阅读和商店这几项能力，以及“用一份简短报告回复”的指令（`agentogami/hosts/designed_delegation.py`）。它以同一个用户的身份运行，但范围更窄：只有读取工具、父运行限额的一部分，以及不晚于父运行的截止时间。它的模型调用和工具调用经过同样的 Gateway 和 Dispatch。限额见 `docs/ARCHITECTURE.md`。

**返回什么。** 辅助智能体的最终文字，放在一份回执里，回执包含它的运行 id、状态、输出、已有的部分输出，以及它触及的限额（如果有的话）（`agentogami/kernel/runtime/children.py` 中的 `child_outcome`）。父运行的工具调用会等着它。

**为什么这份报告是不可信的文字。** 辅助智能体会读到父运行永远看不到的材料，例如网页和文档。这些材料里可能含有试图发号施令的文字。报告是数据。两个子工具 `delegate` 和 `deep_search` 都把自己的结果声明为 `untrusted`（`agentogami/kernel/dispatch/children.py`）。父运行的下一个请求会把报告包进与任何检索到的文字相同的 `<untrusted_tool_result>` 块里（`agentogami/kernel/context/tail.py`）。`delegate` 工具自己的描述会告诉父运行，这份报告是辅助智能体的陈述，转交给别人之前要先核对（`agentogami/hosts/designed_delegation.py`）。对应的测试是 `tests/kernel/runtime/test_child_tool.py`。

深度搜索目前只是开发用的路径。它是一个固定的、只带网页工具的辅助智能体，用在 `dev` 部署的 `research` 配置档上。只有当报告的来源确实被该辅助智能体的运行引用过时，报告才会被接受（`agentogami/hosts/deep_search.py`）。

## 4. 运行在等待时发生了什么

**等待审批。** 当策略说要询问（Ask）时，Dispatch 会提交一条操作行和一条审批行，然后抛出 SDK 的 `ApprovalRequired`（`agentogami/kernel/dispatch/capability.py`、`agentogami/kernel/policy/requests.py`）。这次运行以 `waiting_approval` 结束当前这一段，并放弃它的 worker（`agentogami/kernel/runtime/lifecycle.py`）。没有任何东西在内存里等待。由人用 `GET /api/approvals` 列出卡片，并用 `POST /api/approvals/{approval_id}` 对某一张做出决定（`agentogami/hosts/approval_routes.py`）。当这次运行最后一个待处理的审批被决定之后，这次运行会被标记为待恢复，由一个 worker 认领（`agentogami/kernel/runtime/lifecycle.py` 中的 `approvals_decided`）。决定来自已保存的行，绝不来自模型的文字（`agentogami/kernel/runtime/approval_resume.py`）。然后每个被批准的调用都要经过准入。没人决定的审批会过期，超过截止时间的运行会以 `limit_reached(deadline)` 结束（同一文件里的 `sweep_approvals` 和 `sweep_deadlines`）。

**等待某个人。** 需要答案的智能体，会以一个问题作为输出来结束这一轮：最多五个问题，每个问题最多四个选项（`agentogami/kernel/compose/questions.py`）。这一轮就算完成。这个人的回复会在同一个会话里开始新的运行。转交给员工（`agentogami/capabilities/handoff/descriptor.py`）的工作方式和审批类似：运行一直等到员工接手或关闭这个案子。

**崩溃之后。** worker 在运行期间让它的租约保持有效。进程死掉后，租约过期，扫描器收回这次运行：代数加一，所以旧 worker 之后的写入都会被拒绝，状态变成 `interrupted`（`agentogami/kernel/runtime/lifecycle.py` 中的 `recover`，`agentogami/kernel/runtime/lease.py`）。

然后扫描器会查看每一个已被准入、但没有记录结果的写操作（`agentogami/kernel/dispatch/reconciliation.py`）。它永远不会盲目地再次发送这样的写操作。它怎么做，取决于工具的效果类别（`agentogami/contracts.py` 中的 `EffectClass`，`agentogami/kernel/dispatch/followup.py`）：

| 效果类别 | 结果不明的写操作 |
|---|---|
| `WRITE_IDEMPOTENT` | 用同一个幂等键再次发送同一个调用，且只在工具声明的窗口之内。 |
| `WRITE_RECONCILABLE` | 先运行工具的 `lookup_outcome`。只有查询显示这次写入没有发生，才会跟着再发送一次。 |
| `WRITE_UNSAFE` | 该操作变为 `unknown`。不会再发送任何东西。 |

仍然结果不明的写操作，会让这次运行进入 `needs_reconciliation`，并且它不会自己继续。一个有权对这次运行的工作区操作的人，会记录 `applied` 或 `not_applied`（`POST /api/operations/{op_id}/resolve`，`agentogami/hosts/unknown_routes.py`）。运营者可以用 `agentogami reconcile` 做同样的事。这条记录只是证据：不会发送任何东西。

恢复是一个明确的请求，即 `POST /api/runs/{run_id}/resume`（`agentogami/hosts/api.py`）。下一次认领会加载这次运行已保存的消息，然后继续。模型发出但 Dispatch 从未回答的调用，会作为一个新的调用再经过一次 Dispatch。读操作会再运行一次。写操作按新的调用来评估。已经提交的操作会返回它保存的结果。永远不会凭空捏造任何结果。

## 5. 审批：它在哪里、绑定什么、谁来批准

**它在哪里。** 审批不是模型循环上的一个标志，也不是工具内部的代码。它位于 Dispatch 和策略里，处在模型的调用与工具主体之间。工具主体永远看不到没有被准入的调用。引擎不使用 SDK 自带的审批开关，因为它们会在 Dispatch 来得及查看之前就把调用推迟掉（`AGENTS.md`）。有三个部分：

1. 决定。当工具的 `approval` 规则要求询问（`ApprovalAlways`，或带有关于参数的谓词的 `ApprovalWhen`），或者工具的效果类别未知时，`evaluate` 返回询问（`agentogami/kernel/policy/evaluation.py`）。
2. 卡片。操作行（只由 Dispatch 写入）和审批行（只由策略写入）在运行暂停之前提交。
3. 使用。审批在准入事务内被消耗，同时消耗的还有预算预留和已提交的意图（`agentogami/kernel/dispatch/admission.py`、`agentogami/kernel/policy/consume.py`）。

**它绑定什么。** 审批行里有操作 id、工具的版本、请求者、审批人规则、不晚于运行截止时间的过期时间，以及一个摘要。这个摘要是对客户、主体、工具、它的版本、规范化的参数、资源和前置条件计算的 SHA-256（`agentogami/kernel/dispatch/prepare.py` 中的 `action_digest`）。在准入时，`consume` 会把其中每一项与即将运行的调用做比较。不一致就被拒绝。一个审批只能使用一次。审批人的屏幕会发回它所展示内容的摘要，不同的摘要就是冲突，不会改变任何东西（`agentogami/kernel/policy/decisions.py`）。工具的新版本会取代旧版本尚未处理的审批（`agentogami/kernel/policy/approval_lifecycle.py`）。

**谁可以批准。** 只有具有用户主体身份的人。模型、工具、辅助智能体或服务都不行，因为决定路由需要一个人的 bearer 令牌，而没有任何工具能到达它（`agentogami/hosts/approval_routes.py`）。部署当前的权限会在做决定时读取，并在准入时再读一次（`agentogami/kernel/policy/decisions.py`、`agentogami/kernel/policy/consume.py`）：

- 这个人必须拥有卡片的审批人规则所指明的角色；当规则写着 `not_requester` 时，他不能是请求者。
- 执行类工具的卡片，或需要客户员工的工具的卡片，需要客户员工中的一员。
- 由无进展停止产生的卡片，只能由提出请求的人来决定。
- 对某些工具，只有请求者或管理员可以决定这张卡片。
- 由一位审批人决定。需要多位的规则会被拒绝。

员工还可以保存一条规则，让匹配的调用在准入事务内由代码批准，直至每日上限。它只适用于已构建智能体的连接器、自定义工具和邮件的写操作。它写下的审批指明的是规则，而不是某个人（`agentogami/kernel/policy/by_rule.py`）。

## 6. 引擎保证什么，以及每一项对应的测试

| 保证 | 实现位置 | 证明它的测试 |
|---|---|---|
| 每一次模型调用在发送之前都已被准入并记录。被拒绝的准入不会发送任何东西。重试、回退和流各有自己的尝试记录。 | `agentogami/kernel/gateway/model.py`、`agentogami/kernel/budget/brake.py` | `tests/kernel/gateway/test_governed_model.py`（发送时记录已存在；被拒绝时不发送）、`tests/conformance/test_a1_model_census.py`（每个提供方请求恰好对应一次尝试） |
| 只有 Gateway 能接触提供方。 | `agentogami/kernel/gateway/build.py` | `tests/kernel/gateway/test_gateway_choke_point.py`、`tests/test_import_contracts.py` |
| 每个工具调用都经过 Dispatch 并持有令牌。没有声明的工具永远不会运行。 | `agentogami/kernel/dispatch/capability.py`、`agentogami/kernel/dispatch/guard.py` | `tests/conformance/test_a2_tool_census.py` |
| 每个写操作都在对其确切参数、工具版本和请求者的审批之下运行。参数改了、版本改了、审批过期或第二次使用，都会被拒绝，并且效果只发生一次。 | `agentogami/kernel/dispatch/admission.py`、`agentogami/kernel/policy/consume.py` | `tests/conformance/test_b2_binding.py`、`tests/conformance/test_b1_durable_approval.py`（暂停、杀掉进程、重启、批准：只执行一次）、`tests/kernel/runtime/test_dispatch_admission.py` |
| 只有部署当前认识的人，并且拥有卡片所指明的角色，才能批准。 | `agentogami/kernel/policy/decisions.py` | `tests/kernel/runtime/test_approval_decisions.py`（`test_decision_uses_current_exact_authority`） |
| 结果不明的写操作永远不会被盲目地再次发送。丢失回复或崩溃之后，按效果类别的不同，由同一个键、一次查询或一个人来解决。 | `agentogami/kernel/dispatch/followup.py`、`agentogami/kernel/dispatch/reconciliation.py` | `tests/conformance/test_b3_lost_response.py`、`tests/conformance/test_b4_crash_points.py` |
| 每张表一个写入者。内核代码只从拥有这张表的包里写这张表。 | `agentogami/kernel/state/writers.py` | `tests/kernel/state/test_state_single_writer.py`、`tests/kernel/state/test_state_writer_map_lint.py` |

开发者自己的智能体，可以用 `agentogami test`（`agentogami/hosts/test.py`）对自己的组合运行随包发布的一致性测试套件。具体做法见 `CONTRIBUTING.md`。

## 下一步

- [架构](../../ARCHITECTURE.md)：各个包、咽喉点和十二条规则。
- [受治理的工具与 MCP](../../MCP-AND-TOOLS.md)：编写工具和审批。
- [参考参数](../../REFERENCE-PARAMETERS.md)：每个默认值和限额。
