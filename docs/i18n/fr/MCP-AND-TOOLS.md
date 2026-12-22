---
translation:
  source: 8b3788b1b2b9
  status: "draft, needs a native reader"
---
# Outils gouvernés et MCP

Pour qui : les développeurs qui écrivent des outils pour un agent, ou qui connectent un agent à Claude, Cursor ou VS Code · 5 minutes

Agentogami traite les **outils** et les **canaux de diffusion** comme des contrats gouvernés :

1. **À l’intérieur d’un agent :** les outils métier sont des fonctions Python typées, décorées avec `@tool(ToolSpec(...))` de `agentogami.api`. Chaque appel passe par **Dispatch** pour les contrôles de permission, l’admission au budget, les délais d’expiration et (pour les écritures) les approbations humaines liées à un hachage.
2. **À l’extérieur d’un agent :** chaque agent en production peut servir trois canaux simultanément à partir d’un même runtime : **MCP en HTTP streamable (`POST /mcp`)**, une **API compatible OpenAI (`/v1/chat/completions`)** et un **chat web / widget intégrable**.

---

## Partie 1 : écrire des outils gouvernés (`agentogami.api`)

Un outil ne reçoit jamais de JSON brut non validé venant du LLM. Dispatch valide les entrées par rapport à votre `input_model` Pydantic, vérifie les `scopes` et la politique `approval`, puis transmet une `AuthorizedAction` à votre fonction.

### Un outil en lecture seule (`EffectClass.READ`, `approval=NEVER`)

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

### Un outil d’écriture réconciliable soumis à approbation (`EffectClass.WRITE_RECONCILABLE`, `approval=ALWAYS`)

Les outils d’écriture déclarent :
- **`resolve_resource`** : l’identifiant canonique de la cible, pour l’audit et le verrouillage.
- **`describe`** : un résumé de l’action en langage clair, montré au relecteur humain (le hachage SHA-256 de ce contenu lie l’approbation !).
- **`lookup_outcome`** : une vérification d’idempotence avec `action.idempotency_key`, pour qu’une coupure réseau incertaine n’exécute jamais une écriture deux fois.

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

Associez-le à une politique d’approbation dans `agent.yaml` :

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

Des exemples exécutables se trouvent dans [`examples/`](../../../examples).

---

## Partie 2 : connecter un agent en production à Claude, Cursor et VS Code (MCP)

Lorsqu’un agent est livré avec `mcp: true` ([`agentogami/hosts/delivery_mcp.py`](../../../agentogami/hosts/delivery_mcp.py)), l’hôte monte un **serveur MCP HTTP streamable** sans état sur `POST /mcp`, à côté de `/v1` :

- **Outils exposés :**
  - `ask(message, conversation_id?)` : envoie un tour à l’agent gouverné, diffuse des notifications de progression et renvoie des réponses avec leurs citations de sources.
  - `get_run(run_id, wait_s?)` : interroge ou attend une exécution longue ou en pause pour approbation.
- **Ressource exposée :** `agent://card` : décrit la mission et les capacités de l’agent.
- **Gouvernance préservée :** une authentification par jeton Bearer est exigée (`Authorization: Bearer <AGENT_API_KEY>`), les requêtes de navigateur d’une autre origine sont refusées (`403`), les extraits bruts de la base de connaissances ne sont jamais déversés en contournant Dispatch, et **un client MCP ne peut jamais approuver lui-même une écriture** (une écriture renvoie `waiting_approval` jusqu’à ce qu’un humain l’approuve dans la boîte de réception de Studio).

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

### SDK OpenAI Python et TypeScript (`/v1/chat/completions`)

Chaque agent client livré parle aussi le protocole standard OpenAI Chat Completions :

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

## Suite

- [Utiliser votre agent](../../USE-YOUR-AGENT.md) : clés, limites et erreurs pour l’API et MCP, ainsi que la page de chat et le widget.
- [Ajouter une connexion](../../ADDING-A-CONNECTION.md) : apprendre au designer un nouveau système extérieur.
- [Comment un agent fonctionne ici](../../HOW-AN-AGENT-WORKS.md) : où se placent dispatch et les approbations dans un tour.
