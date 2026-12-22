---
translation:
  source: 8b3788b1b2b9
  status: "draft, needs a native reader"
---
# Herramientas gobernadas y MCP

Para quién: desarrolladores que escriben herramientas para un agente o que conectan un agente a Claude, Cursor o VS Code · 5 minutos

Agentogami trata las **herramientas** y los **canales de entrega** como contratos gobernados:

1. **Dentro de un agente:** las herramientas de dominio son funciones de Python tipadas, decoradas con `@tool(ToolSpec(...))` de `agentogami.api`. Cada llamada pasa por **Dispatch**, que aplica las comprobaciones de permisos, la admisión de presupuesto, los tiempos límite y (en las escrituras) las aprobaciones humanas ligadas a un hash.
2. **Fuera de un agente:** cada agente activo puede servir tres canales a la vez desde un mismo runtime: **MCP por HTTP streamable (`POST /mcp`)**, una **API compatible con OpenAI (`/v1/chat/completions`)** y un **chat web / widget incrustable**.

---

## Parte 1: escribir herramientas gobernadas (`agentogami.api`)

Las herramientas nunca reciben JSON del LLM sin validar. Dispatch valida las entradas contra tu `input_model` de Pydantic, comprueba `scopes` y la política `approval`, y pasa una `AuthorizedAction` a tu función.

### Una herramienta de solo lectura (`EffectClass.READ`, `approval=NEVER`)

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

### Una herramienta de escritura reconciliable con aprobación (`EffectClass.WRITE_RECONCILABLE`, `approval=ALWAYS`)

Las herramientas de escritura declaran:
- **`resolve_resource`**: el identificador canónico del destino, para la auditoría y el bloqueo.
- **`describe`**: un resumen de la acción en lenguaje claro que se muestra al revisor humano (¡su hash de contenido SHA-256 es lo que ata la aprobación!).
- **`lookup_outcome`**: una comprobación de idempotencia con `action.idempotency_key`, para que una caída incierta de la red nunca ejecute una escritura dos veces.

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

Combínala con una política de aprobación en `agent.yaml`:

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

Hay ejemplos ejecutables en [`examples/`](../../../examples).

---

## Parte 2: conectar un agente activo a Claude, Cursor y VS Code (MCP)

Cuando un agente se entrega con `mcp: true` ([`agentogami/hosts/delivery_mcp.py`](../../../agentogami/hosts/delivery_mcp.py)), el host monta un **servidor MCP HTTP streamable** sin estado en `POST /mcp`, junto a `/v1`:

- **Herramientas expuestas:**
  - `ask(message, conversation_id?)`: envía un turno al agente gobernado, transmite notificaciones de progreso y devuelve respuestas con citas de sus fuentes.
  - `get_run(run_id, wait_s?)`: consulta o espera una ejecución larga o en pausa por una aprobación.
- **Recurso expuesto:** `agent://card`: describe el propósito y las capacidades del agente.
- **Gobernanza conservada:** se exige autenticación con token Bearer (`Authorization: Bearer <AGENT_API_KEY>`), se rechazan las peticiones del navegador entre orígenes (`403`), los fragmentos de conocimiento en bruto nunca se vuelcan fuera de Dispatch, y **un cliente MCP nunca puede aprobarse a sí mismo una escritura** (una escritura devuelve `waiting_approval` hasta que una persona la aprueba en la bandeja de entrada de Studio).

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

### SDK de OpenAI para Python y TypeScript (`/v1/chat/completions`)

Cada agente de cliente entregado también habla el protocolo estándar de Chat Completions de OpenAI:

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

## Siguientes pasos

- [Usa tu agente](../../USE-YOUR-AGENT.md): claves, límites y errores de la API y de MCP, y la página de chat y el widget.
- [Añadir una conexión](../../ADDING-A-CONNECTION.md): enseña al diseñador un nuevo sistema externo.
- [Cómo funciona un agente aquí](../../HOW-AN-AGENT-WORKS.md): dónde se sitúan dispatch y las aprobaciones en un turno.
