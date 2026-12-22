---
translation:
  source: 8b3788b1b2b9
  status: "draft, needs a native reader"
---
# ابزارهای کنترل‌شده و MCP

این صفحه برای چه کسی است: توسعه‌دهندگانی که برای یک دستیار ابزار می‌نویسند، یا یک دستیار را به Claude، Cursor یا VS Code وصل می‌کنند — ۵ دقیقه

Agentogami **ابزارها** و **مسیرهای تحویل** را قراردادهایی کنترل‌شده می‌داند:

1. **درون یک دستیار:** ابزارهای حوزه‌ای توابع پایتونِ تایپ‌دار هستند که با `@tool(ToolSpec(...))` از `agentogami.api` علامت‌گذاری می‌شوند. هر فراخوانی از **Dispatch** می‌گذرد تا مجوزها، پذیرش بودجه، زمان‌سنج‌ها و (برای نوشتن) تأییدهای انسانیِ وابسته به هش بررسی شوند.
2. **بیرون از یک دستیار:** هر دستیار فعال می‌تواند همزمان سه مسیر را از یک زمان‌اجرا ارائه دهد: **MCP با Streamable HTTP (`POST /mcp`)**، یک **API سازگار با OpenAI (`/v1/chat/completions`)** و یک **گفتگوی وب / ابزارک قابل جاسازی**.

---

## بخش ۱: نوشتن ابزارهای کنترل‌شده (`agentogami.api`)

ابزارها هرگز JSON خام و اعتبارسنجی‌نشدهٔ مدل را دریافت نمی‌کنند. Dispatch ورودی‌ها را با `input_model` شما (یک مدل Pydantic) می‌سنجد، سیاست `scopes` و `approval` را بررسی می‌کند و یک `AuthorizedAction` به تابع شما می‌دهد.

### ابزار فقط‌خواندنی (`EffectClass.READ`، `approval=NEVER`)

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

### ابزار نوشتنِ قابل‌تطبیق با تأیید (`EffectClass.WRITE_RECONCILABLE`، `approval=ALWAYS`)

ابزارهای نوشتن این‌ها را تعریف می‌کنند:
- **`resolve_resource`**: شناسهٔ استانداردِ هدف، برای ثبت و قفل‌گذاری.
- **`describe`**: خلاصهٔ ساده و قابل‌فهم از کار، که به بازبین انسانی نشان داده می‌شود (هش SHA-256 محتوای آن، تأیید را به همین متن می‌بندد!).
- **`lookup_outcome`**: بررسی تکراری‌نبودن با `action.idempotency_key` تا قطع نامعلوم شبکه هرگز باعث دوبار اجرا شدن یک نوشتن نشود.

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

آن را با یک سیاست تأیید در `agent.yaml` جفت کنید:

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

نمونه‌های اجرایی را در [`examples/`](../../../examples) ببینید.

---

## بخش ۲: وصل کردن یک دستیار فعال به Claude، Cursor و VS Code (MCP)

وقتی دستیاری با `mcp: true` تحویل داده شود ([`agentogami/hosts/delivery_mcp.py`](../../../agentogami/hosts/delivery_mcp.py))، میزبان یک **سرور MCP بدون حالت با Streamable HTTP** را در `POST /mcp` کنار `/v1` راه می‌اندازد:

- **ابزارهایی که ارائه می‌شود:**
  - `ask(message, conversation_id?)` — یک نوبت به دستیار کنترل‌شده می‌فرستد، اعلان‌های پیشرفت را جاری می‌کند و پاسخ‌ها را همراه با منبع برمی‌گرداند.
  - `get_run(run_id, wait_s?)` — اجرایی را که طولانی است یا منتظر تأیید مانده بررسی می‌کند یا منتظرش می‌ماند.
- **منبعی که ارائه می‌شود:** `agent://card` — هدف و توانایی‌های دستیار را شرح می‌دهد.
- **کنترل حفظ می‌شود:** احراز هویت با توکن Bearer لازم است (`Authorization: Bearer <AGENT_API_KEY>`)، درخواست‌های مرورگر از مبدأ دیگر رد می‌شوند (`403`)، تکه‌های خام دانش هرگز بیرون از Dispatch رها نمی‌شوند، و **یک کلاینت MCP هرگز نمی‌تواند عمل نوشتن را خودش تأیید کند** (یک نوشتن تا وقتی انسانی آن را در صندوق ورودی Studio تأیید نکند، `waiting_approval` برمی‌گرداند).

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

### SDKهای OpenAI برای Python و TypeScript (`/v1/chat/completions`)

هر دستیار مشتری که تحویل داده شود، پروتکل استاندارد OpenAI Chat Completions را هم می‌فهمد:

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

## گام بعدی

- [استفاده از دستیارتان](USE-YOUR-AGENT.md): کلیدها، سقف‌ها و خطاهای API و MCP، و صفحهٔ گفتگو و ابزارک.
- [افزودن یک اتصال](ADDING-A-CONNECTION.md): یک سامانهٔ بیرونیِ تازه را به طراح یاد بدهید.
- [دستیار اینجا چگونه کار می‌کند](HOW-AN-AGENT-WORKS.md): جای Dispatch و تأییدها در یک نوبت.
