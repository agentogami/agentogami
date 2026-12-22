---
translation:
  source: 8b3788b1b2b9
  status: "draft, needs a native reader"
---
# 受治理的工具与 MCP

适合谁：为智能体编写工具的开发者，或想把智能体接入 Claude、Cursor、VS Code 的开发者 · 5 分钟

Agentogami 把**工具**和**交付渠道**都当作受治理的契约：

1. **智能体内部：** 领域工具是带类型的 Python 函数，用 `agentogami.api` 中的 `@tool(ToolSpec(...))` 装饰。每次调用都要经过 **Dispatch**，由它做权限检查、预算准入、超时控制，并且（对写操作）要求与内容哈希绑定的人工审批。
2. **智能体外部：** 每个已上线的智能体可以在同一个运行时里同时提供三个渠道：**Streamable HTTP MCP（`POST /mcp`）**、**兼容 OpenAI 的 API（`/v1/chat/completions`）**，以及**可嵌入的网页聊天 / 组件（Widget）**。

---

## 第一部分：编写受治理的工具（`agentogami.api`）

工具永远不会收到未经校验的、模型生成的原始 JSON。Dispatch 会按你的 Pydantic `input_model` 校验输入，检查 `scopes` 和 `approval` 策略，然后把 `AuthorizedAction` 交给你的函数。

### 只读工具（`EffectClass.READ`，`approval=NEVER`）

```python
from pydantic import BaseModel
from agentogami.api import AuthorizedAction, EffectClass, NEVER, ToolContext, ToolOutcome, ToolSpec, tool


class OrderLookup(BaseModel):
    order_id: str


@tool(ToolSpec(
    name="orders.lookup",
    version="1",
    input_model=OrderLookup,
    effect=EffectClass.READ,
    scopes=frozenset({"orders.read"}),
    approval=NEVER,
))
async def lookup_order(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    args = OrderLookup.model_validate(action.prepared.args)
    order = await ctx.deps.orders.get(args.order_id)
    return ToolOutcome.success(
        receipt=None,
        model_result=f"Order {args.order_id}: status={order.status}, total=${order.total_usd:.2f}",
    )
```

### 需要审批、可对账的写工具（`EffectClass.WRITE_RECONCILABLE`，`approval=ALWAYS`）

写工具需要声明：
- **`resolve_resource`**：目标资源的规范标识，用于审计和加锁。
- **`describe`**：展示给人工审批人看的、用平实语言写成的操作摘要（审批绑定的正是它的 SHA-256 内容哈希）。
- **`lookup_outcome`**：用 `action.idempotency_key` 做幂等检查，这样网络中断、结果不明时，写操作也不会被重复执行。

```python
from pydantic import BaseModel, Field
from agentogami.api import (
    ALWAYS, AuthorizedAction, EffectClass, Lookup, LookupAbsent, LookupFound,
    ToolContext, ToolOutcome, ToolSpec, tool,
)


class IssueRefund(BaseModel):
    order_id: str
    amount_usd: float = Field(gt=0, le=500)
    reason: str


async def find_refund_by_key(ref: str, ctx: ToolContext) -> Lookup:
    existing = await ctx.deps.orders.find_refund(idempotency_key=ref)
    return LookupFound(receipt={"refund_id": existing.id}) if existing else LookupAbsent()


@tool(ToolSpec(
    name="orders.issue_refund",
    version="1",
    input_model=IssueRefund,
    effect=EffectClass.WRITE_RECONCILABLE,
    scopes=frozenset({"orders.refund"}),
    approval=ALWAYS,
    resolve_resource=lambda a, ctx: f"order:{a.order_id}",
    describe=lambda a: f"Refund ${a.amount_usd:.2f} for order {a.order_id} ({a.reason})",
    lookup_outcome=find_refund_by_key,
))
async def issue_refund(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    args = IssueRefund.model_validate(action.prepared.args)
    refund = await ctx.deps.orders.create_refund(
        order_id=args.order_id,
        amount_usd=args.amount_usd,
        reason=args.reason,
        idempotency_key=action.idempotency_key,
    )
    return ToolOutcome.success(
        receipt={"refund_id": refund.id},
        model_result=f"Issued refund {refund.id} (${args.amount_usd:.2f}) for order {args.order_id}.",
    )
```

在 `agent.yaml` 中为它配上审批策略：

```yaml
policy:
  roles:
    support_agent: [orders.read]
    support_lead: [orders.read, orders.refund]
  approvals:
    orders.issue_refund:
      reviewers: { role: support_lead, not_requester: true }
      expires_after: 24h
```

可运行的示例见 [`examples/`](../../../examples)。

---

## 第二部分：把已上线的智能体接入 Claude、Cursor 和 VS Code（MCP）

当智能体以 `mcp: true` 交付时（[`agentogami/hosts/delivery_mcp.py`](../../../agentogami/hosts/delivery_mcp.py)），主机会在 `/v1` 旁边挂载一个无状态的 **Streamable HTTP MCP 服务器**，地址是 `POST /mcp`：

- **提供的工具：**
  - `ask(message, conversation_id?)`：向受治理的智能体发送一轮消息，以通知形式流式返回进度，并返回带来源引用的回答。
  - `get_run(run_id, wait_s?)`：轮询或等待一次耗时较长、或因审批而暂停的运行。
- **提供的资源：** `agent://card`，描述智能体的用途和能力。
- **治理保持不变：** 必须使用 Bearer 令牌认证（`Authorization: Bearer <AGENT_API_KEY>`），跨源的浏览器请求会被拒绝（`403`），原始的知识片段不会绕过 Dispatch 被直接输出，并且 **MCP 客户端永远无法自己批准写操作**（写操作会返回 `waiting_approval`，直到有人在 Studio 的收件箱（Inbox）里批准）。

### Claude Code CLI

```bash
claude mcp add --transport http my-support-agent https://your-agent.example.com/mcp \
  --header "Authorization: Bearer ${AGENT_API_KEY}"
```

### Cursor（`.cursor/mcp.json`）/ VS Code（`.vscode/mcp.json`）

```json
{
  "mcpServers": {
    "my-support-agent": {
      "url": "https://your-agent.example.com/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_AGENT_API_KEY"
      }
    }
  }
}
```

### OpenAI Python 和 TypeScript SDK（`/v1/chat/completions`）

每个交付出去的客户智能体都同样支持标准的 OpenAI Chat Completions 协议：

```python
import os
from openai import OpenAI

client = OpenAI(
    base_url="https://your-agent.example.com/v1",
    api_key=os.environ["AGENT_API_KEY"],
)

resp = client.chat.completions.create(
    model="refund-approval-desk",
    messages=[{"role": "user", "content": "What is the status of order ORD-4417?"}],
)
print(resp.choices[0].message.content)
```

## 下一步

- [使用你的智能体](../../USE-YOUR-AGENT.md)：API 与 MCP 的密钥、限额和错误，以及聊天页面和网站组件。
- [添加连接](../../ADDING-A-CONNECTION.md)：让设计助手认识一个新的外部系统。
- [智能体在这里如何工作](../../HOW-AN-AGENT-WORKS.md)：Dispatch 和审批在一轮对话中处于什么位置。
