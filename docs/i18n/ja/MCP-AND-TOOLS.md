---
translation:
  source: 8b3788b1b2b9
  status: "draft, needs a native reader"
---
# 統制されたツールとMCP

対象読者: エージェント用のツールを書く開発者、またはエージェントをClaude、Cursor、VS Codeにつなぐ開発者 · 5分

Agentogamiは、**ツール**と**配信チャネル**を、統制された契約として扱います。

1. **エージェントの内側:** ドメインツールは、`agentogami.api`の`@tool(ToolSpec(...))`で修飾した、型付きのPython関数です。すべての呼び出しは**Dispatch**を通り、権限の確認、予算の受け入れ、タイムアウト、そして（書き込みの場合は）ハッシュに束縛された人間の承認が行われます。
2. **エージェントの外側:** 公開中のエージェントは、1つのランタイムから3つのチャネルを同時に提供できます。**Streamable HTTP MCP（`POST /mcp`）**、**OpenAI互換API（`/v1/chat/completions`）**、そして**埋め込み可能なWebチャット／ウィジェット**です。

---

## パート1: 統制されたツールを書く（`agentogami.api`）

ツールが、検証されていないLLMのJSONをそのまま受け取ることはありません。Dispatchが、あなたのPydantic `input_model`に照らして入力を検証し、`scopes`と`approval`のポリシーを確認してから、`AuthorizedAction`をあなたの関数に渡します。

### 読み取り専用のツール（`EffectClass.READ`、`approval=NEVER`）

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

### 承認が必要で、照合できる書き込みツール（`EffectClass.WRITE_RECONCILABLE`、`approval=ALWAYS`）

書き込みツールは、次の3つを宣言します。
- **`resolve_resource`**: 監査とロックのための、正規化された対象の識別子です。
- **`describe`**: 人間のレビュアーに見せる、平易な言葉による操作の要約です（そのSHA-256コンテンツハッシュに、承認が束縛されます）。
- **`lookup_outcome`**: `action.idempotency_key`を使った冪等性の確認です。ネットワークの切断で結果が不明になっても、書き込みが二重に実行されることはありません。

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

これに、`agent.yaml`の承認ポリシーを組み合わせます。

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

実際に動かせる例は、[`examples/`](../../../examples)にあります。

---

## パート2: 公開中のエージェントをClaude、Cursor、VS Codeにつなぐ（MCP）

エージェントを`mcp: true`で配信すると（[`agentogami/hosts/delivery_mcp.py`](../../../agentogami/hosts/delivery_mcp.py)）、ホストは、ステートレスな**Streamable HTTP MCPサーバー**を`/v1`と並べて`POST /mcp`に用意します。

- **公開されるツール:**
  - `ask(message, conversation_id?)`: 統制されたエージェントにターンを送り、進捗の通知をストリーミングし、出典付きの回答を返します。
  - `get_run(run_id, wait_s?)`: 長くかかる実行、または承認待ちで止まっている実行を、ポーリングまたは待機します。
- **公開されるリソース:** `agent://card`。エージェントの目的と機能を説明します。
- **統制は保たれます:** Bearerトークンによる認証が必要です（`Authorization: Bearer <AGENT_API_KEY>`）。別オリジンからのブラウザーのリクエストは拒否されます（`403`）。ナレッジの生のチャンクがDispatchを迂回して出力されることはありません。そして、**MCPクライアントが書き込みアクションを自分で承認することは決してできません**（書き込みは、人間がStudioの受信トレイ（Inbox）で承認するまで`waiting_approval`を返します）。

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

### OpenAIのPythonおよびTypeScript SDK（`/v1/chat/completions`）

納品されたお客様向けのエージェントは、どれも標準のOpenAI Chat Completionsのワイヤー形式でも話せます。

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

## 次のステップ

- [エージェントを使う](../../USE-YOUR-AGENT.md): APIとMCPのキー、上限、エラー。そしてチャットページとウィジェット。
- [接続を追加する](../../ADDING-A-CONNECTION.md): 外部の新しいシステムをデザイナーに教えます。
- [エージェントの仕組み](../../HOW-AN-AGENT-WORKS.md): Dispatchと承認が、ターンのどこにあるか。
