---
translation:
  source: 8b3788b1b2b9
  status: "draft, needs a native reader"
---
# 거버넌스가 적용된 도구와 MCP

대상: 에이전트용 도구를 작성하거나, 에이전트를 Claude, Cursor, VS Code에 연결하려는 개발자 · 5분

Agentogami는 **도구**와 **전달 채널**을 거버넌스가 적용된 계약으로 다룹니다.

1. **에이전트 안에서:** 업무용 도구는 `agentogami.api`의 `@tool(ToolSpec(...))`로 장식한, 타입이 있는 Python 함수입니다. 모든 호출은 **Dispatch**를 거치며, Dispatch가 권한 확인, 예산 승인, 타임아웃, (쓰기의 경우) 해시에 묶인 사람의 승인을 처리합니다.
2. **에이전트 밖에서:** 라이브 에이전트는 하나의 런타임에서 세 채널을 동시에 제공할 수 있습니다. **Streamable HTTP MCP(`POST /mcp`)**, **OpenAI 호환 API(`/v1/chat/completions`)**, **삽입형 웹 채팅/위젯**입니다.

---

## 1부: 거버넌스가 적용된 도구 작성 (`agentogami.api`)

도구는 검증되지 않은 LLM의 원본 JSON을 받지 않습니다. Dispatch가 Pydantic `input_model`로 입력을 검증하고, `scopes`와 `approval` 정책을 확인한 뒤, `AuthorizedAction`을 함수에 넘깁니다.

### 읽기 전용 도구 (`EffectClass.READ`, `approval=NEVER`)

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

### 승인이 필요한 조정 가능한 쓰기 도구 (`EffectClass.WRITE_RECONCILABLE`, `approval=ALWAYS`)

쓰기 도구는 다음을 선언합니다.
- **`resolve_resource`**: 감사와 잠금에 쓰는 대상의 정식 식별자.
- **`describe`**: 사람 검토자에게 보여 주는 쉬운 말의 작업 요약. 이 요약의 SHA-256 콘텐츠 해시에 승인이 묶입니다.
- **`lookup_outcome`**: `action.idempotency_key`로 하는 멱등성 확인. 네트워크가 끊겨 결과가 불확실해도 쓰기가 두 번 실행되지 않게 합니다.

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

`agent.yaml`에 승인 정책을 함께 지정합니다.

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

바로 실행할 수 있는 예제는 [`examples/`](../../../examples)에 있습니다.

---

## 2부: 라이브 에이전트를 Claude, Cursor, VS Code에 연결 (MCP)

에이전트를 `mcp: true`로 전달하면 ([`agentogami/hosts/delivery_mcp.py`](../../../agentogami/hosts/delivery_mcp.py)), 호스트가 `/v1`과 나란히 `POST /mcp`에 상태를 저장하지 않는 **Streamable HTTP MCP 서버**를 올립니다.

- **제공하는 도구:**
  - `ask(message, conversation_id?)` — 거버넌스가 적용된 에이전트에 턴 하나를 보내고, 진행 알림을 스트리밍하며, 출처 인용이 달린 답변을 돌려줍니다.
  - `get_run(run_id, wait_s?)` — 오래 걸리거나 승인을 기다리며 멈춘 실행을 폴링하거나 기다립니다.
- **제공하는 리소스:** `agent://card` — 에이전트의 목적과 기능을 설명합니다.
- **유지되는 거버넌스:** Bearer 토큰 인증이 필요하고(`Authorization: Bearer <AGENT_API_KEY>`), 교차 출처 브라우저 요청은 거부되며(`403`), 원본 지식 조각은 Dispatch를 우회해 노출되지 않습니다. 또한 **MCP 클라이언트는 쓰기 작업을 스스로 승인할 수 없습니다.** 쓰기는 사람이 Studio 받은 편지함(Inbox)에서 승인할 때까지 `waiting_approval`을 돌려줍니다.

### Claude Code CLI

```bash
claude mcp add --transport http my-support-agent https://your-agent.example.com/mcp \
  --header "Authorization: Bearer ${AGENT_API_KEY}"
```

### Cursor (`.cursor/mcp.json`) / VS Code (`.vscode/mcp.json`)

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

### OpenAI Python 및 TypeScript SDK (`/v1/chat/completions`)

전달된 모든 고객용 에이전트는 표준 OpenAI Chat Completions 규격도 지원합니다.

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

## 다음 단계

- [에이전트 사용하기](../../USE-YOUR-AGENT.md): API와 MCP의 키, 한도, 오류, 그리고 채팅 페이지와 위젯.
- [연결 추가하기](../../ADDING-A-CONNECTION.md): 디자이너에게 새로운 외부 시스템을 가르칩니다.
- [에이전트는 여기서 어떻게 동작하나](../../HOW-AN-AGENT-WORKS.md): 턴 안에서 Dispatch와 승인이 놓이는 위치.
