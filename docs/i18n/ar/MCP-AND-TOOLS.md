---
translation:
  source: 8b3788b1b2b9
  status: "draft, needs a native reader"
---
# الأدوات المحكومة وMCP

لمن هذا الدليل: المطوّرون الذين يكتبون أدوات لوكيل، أو يربطون وكيلًا بـ Claude أو Cursor أو VS Code · 5 دقائق

تتعامل Agentogami مع **الأدوات** و**قنوات التسليم** بوصفها عقودًا محكومة:

1. **داخل الوكيل:** أدوات المجال هي دوال Python مُنمَّطة، مزيَّنة بـ `@tool(ToolSpec(...))` من `agentogami.api`. يمر كل استدعاء عبر **Dispatch** (موزِّع الأدوات) لفحص الأذونات، وقبول الميزانية، والمهل الزمنية، وللكتابة أيضًا الموافقات البشرية المرتبطة بتجزئة المحتوى.
2. **خارج الوكيل:** يستطيع كل وكيل قيد التشغيل أن يخدم ثلاث قنوات في وقت واحد من بيئة تشغيل واحدة: **MCP عبر Streamable HTTP (`POST /mcp`)**، و**واجهة API متوافقة مع OpenAI (`/v1/chat/completions`)**، و**صفحة محادثة ويب / ودجت قابل للتضمين**.

---

## الجزء 1: كتابة أدوات محكومة (`agentogami.api`)

لا تتلقى الأدوات أبدًا JSON خامًا غير متحقَّق منه من النموذج اللغوي. يتحقق Dispatch من المدخلات وفق `input_model` الخاص بك في Pydantic، ويفحص `scopes` وسياسة `approval`، ثم يمرر `AuthorizedAction` إلى دالتك.

### أداة قراءة فقط (`EffectClass.READ`، `approval=NEVER`)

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

### أداة كتابة قابلة للمطابقة وتتطلب موافقة (`EffectClass.WRITE_RECONCILABLE`، `approval=ALWAYS`)

تعلن أدوات الكتابة ما يلي:
- **`resolve_resource`**: المعرّف القانوني للهدف، للتدقيق وللقفل.
- **`describe`**: ملخص بلغة واضحة للإجراء يُعرض على المراجِع البشري (وتجزئة SHA-256 لمحتواه هي التي ترتبط بها الموافقة).
- **`lookup_outcome`**: فحص لمنع التكرار باستخدام `action.idempotency_key`، حتى لا ينفَّذ أي إجراء كتابة مرتين إذا انقطعت الشبكة ولم تُعرف النتيجة.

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

اقرنها بسياسة موافقات في `agent.yaml`:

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

راجع الأمثلة القابلة للتشغيل في [`examples/`](../../../examples).

---

## الجزء 2: ربط وكيل قيد التشغيل بـ Claude وCursor وVS Code (MCP)

عندما يُسلَّم الوكيل مع `mcp: true` ([`agentogami/hosts/delivery_mcp.py`](../../../agentogami/hosts/delivery_mcp.py))، يركّب المضيف **خادم MCP عبر Streamable HTTP** بلا حالة على المسار `POST /mcp` إلى جانب `/v1`:

- **الأدوات المعروضة:**
  - `ask(message, conversation_id?)`: يرسل دورًا إلى الوكيل المحكوم، ويبث إشعارات التقدم، ويعيد الإجابات مع مصادرها.
  - `get_run(run_id, wait_s?)`: يستعلم عن تشغيل طويل أو متوقف بانتظار موافقة، أو ينتظره.
- **المورد المعروض:** `agent://card`: يصف غرض الوكيل وقدراته.
- **الحوكمة محفوظة:** مصادقة Bearer token مطلوبة (`Authorization: Bearer <AGENT_API_KEY>`)، وتُرفض الطلبات القادمة من المتصفح من أصل آخر (`403`)، ولا تُسلَّم مقاطع المعرفة الخام خارج Dispatch، و**لا يستطيع عميل MCP أبدًا أن يوافق بنفسه على إجراء كتابة** (يعيد إجراء الكتابة الحالة `waiting_approval` إلى أن يوافق عليه إنسان في صندوق الوارد في Studio).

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

### حزمتا OpenAI SDK لـ Python وTypeScript (`/v1/chat/completions`)

كل وكيل عميل مُسلَّم يتحدث أيضًا بصيغة OpenAI Chat Completions القياسية:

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

## بعد ذلك

- [استخدام وكيلك](../../USE-YOUR-AGENT.md): المفاتيح والحدود والأخطاء في API وMCP، وصفحة المحادثة والودجت.
- [إضافة اتصال](../../ADDING-A-CONNECTION.md): علِّم المصمِّم نظامًا خارجيًا جديدًا.
- [كيف يعمل الوكيل هنا](../../HOW-AN-AGENT-WORKS.md): موضع Dispatch والموافقات في الدور الواحد.
