"""Read-only knowledge retrieval and structured escalation tools for examples/rag_docs_support."""

from typing import Literal
from pydantic import BaseModel, Field
from agentogami.api import AuthorizedAction, EffectClass, NEVER, ToolContext, ToolOutcome, ToolSpec, tool

ARTICLES = (
    {
        "id": "DOC-101",
        "title": "Return & Exchange Window",
        "body": "Unopened hardware may be returned within 30 calendar days of delivery with original packaging. Opened items carry a 15% inspection fee unless defective.",
    },
    {
        "id": "DOC-102",
        "title": "Two-Year Hardware Warranty",
        "body": "Manufacturing defects are covered for 24 months from invoice date. Physical damage and unauthorized firmware modifications are excluded.",
    },
    {
        "id": "DOC-103",
        "title": "Shipping & SLA Tiers",
        "body": "Standard ground shipping arrives in 3-5 business days. Express air orders placed before 14:00 UTC ship same day.",
    },
)


class SearchArticles(BaseModel):
    query: str = Field(min_length=2, max_length=300)
    top_k: int = Field(default=3, ge=1, le=5)


class PrepareHandoff(BaseModel):
    topic: Literal["billing_dispute", "warranty_exception", "angry_customer", "other"]
    customer_summary: str = Field(min_length=5, max_length=1000)


@tool(ToolSpec(
    name="kb.search_articles",
    version="1",
    input_model=SearchArticles,
    effect=EffectClass.READ,
    scopes=frozenset({"kb.read"}),
    approval=NEVER,
))
async def search_articles(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    args = SearchArticles.model_validate(action.prepared.args)
    terms = {w.lower() for w in args.query.split() if len(w) > 2}
    scored = sorted(
        ARTICLES,
        key=lambda a: sum(t in (a["title"] + " " + a["body"]).lower() for t in terms),
        reverse=True,
    )[: args.top_k]
    formatted = "\n\n".join(f"[{a['id']}] {a['title']}\n{a['body']}" for a in scored)
    return ToolOutcome.success(receipt=None, model_result=formatted)


@tool(ToolSpec(
    name="kb.prepare_handoff",
    version="1",
    input_model=PrepareHandoff,
    effect=EffectClass.READ,
    scopes=frozenset({"kb.read"}),
    approval=NEVER,
))
async def prepare_handoff(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    args = PrepareHandoff.model_validate(action.prepared.args)
    summary = f"HANDOFF_READY ({args.topic}): {args.customer_summary}"
    return ToolOutcome.success(receipt=None, model_result=summary)
