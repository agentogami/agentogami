"""Guarded retrieval tools (spec 04 v1, 04.30-04.31; design sections 5 and 10.1-10.2, I3/I4).

Only scoped records reach the platform renderer and dispatch's citation port.
The request tail labels a copy through ToolSpec.untrusted; canonical text stays raw.
"""

from __future__ import annotations

import json
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import RunContext, Tool
from pydantic_ai.toolsets import FunctionToolset

from agentogami.contracts import (
    ApprovalNever, CapabilityParts, EffectClass, Passage, Retriever, RunDeps, TenantScope, ToolSpec, ToolsetBinding,
)
from agentogami.kernel.dispatch.native import authorized_for, tool_context_for
from .render import render_passages
from .structure import check_structured


class SearchArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    query: str
    top_k: int = Field(default=25, ge=1)  # spec 04 v1 04.30


class FetchArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    passage_id: str


SEARCH = ToolSpec(name="search_knowledge", version="1", input_model=SearchArgs,
                  effect=EffectClass.READ, approval=ApprovalNever(), scopes=frozenset(), untrusted=True)
FETCH = ToolSpec(name="fetch_passage", version="1", input_model=FetchArgs,
                 effect=EffectClass.READ, approval=ApprovalNever(), scopes=frozenset(), untrusted=True)


_QUALITY_NOTE = (" A passage with quality_source is an authentic case source: pass that object, unchanged, as a"
                 " source of propose_cases. quality_source_refused says why a passage cannot be one.")


class CosineFloorRetriever(Protocol):
    """Optional native policy: bind a cosine floor before fusing ranking scores (04.84)."""
    def with_cosine_floor(self, floor: float) -> Retriever: ...


# Pattern from opencode@aec0b9a packages/opencode/src/tool/grep.ts (L80-101: at most `limit` matches, then
# "(Results truncated. Consider using a more specific path or pattern.)"), with changes: the limit is the size the
# search's own result may take before dispatch spills it (SEARCH's `max_result_tokens`, (4), measured as dispatch
# measures it: 's labelled byte bound, `spill.result_tokens`), and the cut falls between whole passages.
def fit_passages(passages: list[Passage], marks, tool_call_id: str) -> tuple[list[Passage], str]:
    """The best-ranked passages whose rendering, with its note of how many were left out, fits SEARCH's result limit,
    and that rendering. G3 runs 8-10: a library of ~1,500-byte chunks made 25 (and even 10) passages spill in 257 of 275
    searches, so the agent worked from a spill block's start and end. At least one passage is kept: one that alone is
    over the limit is dispatch's to spill."""
    from .fit import fits

    def rendered(count: int) -> str:
        return render_passages(passages[:count], marks, left_out=passages[count:])

    count = len(passages)
    text = rendered(count)
    while count > 1 and not fits(text, SEARCH, tool_call_id):
        count -= 1
        text = rendered(count)
    return passages[:count], text


TIERS = ("basic", "full")


def make_retrieval_tools(retriever: Retriever, *, top_k: int, floor: float | None,
                         index: str | None = None, source_refs=None, tier: str | None = None) -> CapabilityParts:
    """``source_refs`` (96-R): only the host gives it, and only to a quality-enabled spec. An async
    callable ``(identity, index, passages) -> {passage id: SourceRef arguments | refusal text}``.

    ``tier`` (R5, R6, STUDY-2026-11 5): None gives EXACTLY the two tools this function has always given (same specs, schemas,
    descriptions and versions, ``top_k`` default 25). 'basic' gives search version 2, fetch and, with the backend's reading methods,
    ``read_around``; 'full' also gives ``list_knowledge``, ``get_outline`` and ``find_mentions`` and, with the reading methods,
    ``read_section`` and ``read_pages``. They need a backend with the optional ``structure.StructuredRetriever`` methods (and
    ``structure.ReadingRetriever`` for the reading tools); a backend without them (a hosted index, the offline fakes) gets None's two
    tools whatever the tier, because a search that cannot narrow to a source cannot be version 2."""
    if tier is not None and tier not in TIERS:
        raise ValueError(f"retrieval tier must be one of {TIERS}")
    # Ported from hermes-agent@0a374d167 plugins/memory/mem0/__init__.py:Mem0MemoryProvider._search,
    # with changes: required client+tenant scope from the actual call's principal,
    # never its cached configured user id. Re-check record tenants (I4, spec 04.30).
    async def _marks(ctx: RunContext[RunDeps], passages: list[Passage]) -> dict[str, Any] | None:
        return None if source_refs is None else await source_refs(ctx.deps.identity, index, passages)

    async def search(ctx: RunContext[RunDeps], /, **_args: Any) -> str:
        action = authorized_for(SEARCH, ctx)
        args = SearchArgs.model_validate(dict(action.prepared.args))
        principal = ctx.deps.identity.principal
        scope = TenantScope(client_id=principal.client_id, tenant_id=principal.tenant_id)
        limit = min(args.top_k, top_k)
        candidates = await retriever.search(args.query, scope=scope, top_k=limit)
        passages = [passage for candidate in candidates if (passage := Passage.model_validate(candidate)).tenant_id == scope.tenant_id
                    and (floor is None or passage.score >= floor)][:limit]
        marks = await _marks(ctx, passages)
        shown, text = fit_passages(passages, marks, ctx.tool_call_id)
        context = tool_context_for(SEARCH, ctx)
        for passage in shown:   # only what the model gets is cited: the judge and the critic see what it saw
            await context.cite(passage.id, passage.source)
        return text

    search_tool = Tool.from_schema(search, name=SEARCH.name, description="Search knowledge; cite returned passage ids." + _QUALITY_NOTE * (source_refs is not None),
                                   json_schema=SearchArgs.model_json_schema(), takes_ctx=True)

    async def fetch(ctx: RunContext[RunDeps], /, **_args: Any) -> str:
        action = authorized_for(FETCH, ctx)
        args = FetchArgs.model_validate(dict(action.prepared.args))
        principal = ctx.deps.identity.principal
        scope = TenantScope(client_id=principal.client_id, tenant_id=principal.tenant_id)
        candidate = await retriever.fetch(args.passage_id, scope=scope)
        passage = None if candidate is None else Passage.model_validate(candidate)
        # reference get_owned's absence semantics: a foreign record and an unknown id
        # have the same observable answer, with no foreign id/text in the error.
        if passage is None or passage.tenant_id != scope.tenant_id or passage.id != args.passage_id:
            return json.dumps({"error": "Passage not found."})
        await tool_context_for(FETCH, ctx).cite(passage.id, passage.source)
        return render_passages([passage], await _marks(ctx, [passage]))

    fetch_tool = Tool.from_schema(fetch, name=FETCH.name, description="Read a passage in full by its returned id." + _QUALITY_NOTE * (source_refs is not None),
                                  json_schema=FetchArgs.model_json_schema(), takes_ctx=True)
    if tier is not None and check_structured(retriever):
        from .tools import structured_tools
        more = structured_tools(retriever, top_k=top_k, floor=floor, marks=_marks, tier=tier,
                                quality_note=_QUALITY_NOTE * (source_refs is not None))
        return CapabilityParts(toolsets=(ToolsetBinding(toolset=FunctionToolset([more.search, fetch_tool, *more.rest]),
                                                        specs=(more.specs[0], FETCH, *more.specs[1:])),))
    return CapabilityParts(toolsets=(ToolsetBinding(toolset=FunctionToolset([search_tool, fetch_tool]), specs=(SEARCH, FETCH)),))
