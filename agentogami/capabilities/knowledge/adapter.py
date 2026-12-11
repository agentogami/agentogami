"""04.85 dispatched knowledge writes; host-issued selections are the authority.

Like04.49 web tools, SDK arguments are ignored in favor of dispatch's prepared
arguments. Model flags never create a selection or change its exact sources.
"""
import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import RunContext, Tool
from pydantic_ai.toolsets import FunctionToolset

from agentogami.contracts import (ApprovalNever, CapabilityParts, EffectClass, OutcomeKind, RunDeps,
    ToolOutcome, ToolSpec, ToolsetBinding)
from agentogami.kernel.dispatch.native import authorized_for
from agentogami.capabilities.web.outbound import CLIENT_DATA_READ, client_data_read
from agentogami.capabilities.knowledge.fixture import KnowledgeLostResponseFixture


class ProposeArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    url: str = Field(min_length=1, max_length=2048)
    suggested: list[str] = Field(default_factory=list, max_length=3000)


class IngestPagesArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    index: str = Field(min_length=1, max_length=256)
    selection: str = Field(pattern=r"^[a-f0-9]{32}$")
    urls: list[str] = Field(min_length=1, max_length=200)


class IngestDocumentArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    index: str = Field(min_length=1, max_length=256)
    selection: str = Field(pattern=r"^[a-f0-9]{32}$")
    artifact_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class RemoveSourceArgs(BaseModel):
    """P70: exactly the source the client's removal selection names (the host checks the pair; nothing here confirms it)."""
    model_config = ConfigDict(strict=True, extra="forbid")
    index: str = Field(min_length=1, max_length=256)
    selection: str = Field(pattern=r"^[a-f0-9]{32}$")
    source_id: str = Field(pattern=r"^[a-f0-9]{64}$")


# P70 `remove_source` (and `replaces` on ingest_document): a replace or remove of one stored entry, found by a unique match.
# Benchmark: hermes-agent@0a374d16 tools/memory_tool.py:memory_tool (add / replace / remove on one entry; a removal needs the
# approval gate `_apply_write_gate`) and tools/memory_tool_store.py:MemoryStore._edit/_locate (one locked read-modify-write; an
# ambiguous match is refused; a staged write carries the exact entry it was reviewed against). With changes: the entry is a
# knowledge source of the caller's workspace, the approval is the client's host-issued selection (never the model), and it is
# pinned by id and content hash.
# NET-NEW: the default ToolSpec bound (30 s) is shorter than one ingest. Measured offline on the owner's 790,000-character Persian
# PDF (5.6 MB): about 20 s to convert, 960 chunks, which is 10 embedding requests of at most 100 inputs or, under an 8,191-token
# provider window, 54 requests, sent one after the other. A write that times out is recorded as uncertain and needs
# reconciliation. An upload's stored text is reused, so only an artifact that is not an upload converts here, and the converter may
# wait `_EXTRACTION_TIMEOUT_SECONDS` for a slot and take as long again to convert (240 s at 120 s). R2's page re-read follows it,
# on a slot of its own: up to `_KNOWLEDGE_PAGES_SLOT_WAIT_SECONDS` (5 s) to get the slot and `_EXTRACTION_TIMEOUT_SECONDS` to read
# (125 s), and a read that timed out keeps the slot, which is why that wait is short. 240 s + 125 s = 365 s leaves 235 s of the
# 600 s for the embedding requests (about 4 s each for the 54 above); a document that converts in the measured 20 s uses nowhere
# near the worst case. The run's own deadline (900 s interactive) still cuts the call short, since dispatch bounds it by
# min(timeout_s, run time left).
INGEST_TIMEOUT_S = 600.0
# Final end-to-end test (2026-12-11): a removal that landed while the built agent's self-test ran deleted the text the test's next cases
# copy into their test world, and 8 of 26 came back invalid. A removal now waits while a self-test of the workspace is open and
# moving (polled every `REMOVAL_POLL_S`): it goes ahead when the test has finished, when the test has shown no progress for
# `REMOVAL_STALL_S` (one that waits for a slot or is stuck is not waited for), or after `REMOVAL_WAIT_S` in all. The person's
# removal is never refused for a self-test.
# NET-NEW: a self-test of a typical first set (25 cases, four at once) takes two to five minutes and finishes a case every few
# seconds to a minute, so 90 s without a finished case is a test that is not moving; nine minutes in all fits the run's own
# 900 s, and the call's own bound leaves a minute for the removal itself.
REMOVAL_WAIT_S = 540.0
REMOVAL_STALL_S = 90.0
REMOVAL_POLL_S = 5.0
REMOVAL_TIMEOUT_S = REMOVAL_WAIT_S + 60.0


def make_knowledge_tools(service, embedder, *, discovery=None):
    entries = (("propose_pages", ProposeArgs, EffectClass.READ),
               ("ingest_pages", IngestPagesArgs, EffectClass.WRITE_UNSAFE),
               ("ingest_document", IngestDocumentArgs, EffectClass.WRITE_UNSAFE),
               ("remove_source", RemoveSourceArgs, EffectClass.WRITE_UNSAFE))
    specs = tuple(ToolSpec(name=name, version="1", input_model=model, effect=effect,
        approval=ApprovalNever(), scopes=frozenset(), untrusted=True,
        **({"timeout_s": INGEST_TIMEOUT_S} if name in ("ingest_pages", "ingest_document")
           else {"timeout_s": REMOVAL_TIMEOUT_S} if name == "remove_source" else {}),
        resolve_resource=None if effect is EffectClass.READ else lambda args, ctx: f"knowledge:index:{args.index}")
        for name, model, effect in entries)
    tools = []
    for spec, (_, model, _) in zip(specs, entries):
        def implementation(declaration, input_model):
            async def execute(ctx: RunContext[RunDeps], /, **_args: Any):
                action = authorized_for(declaration, ctx)
                args = input_model.model_validate(action.prepared.model_dump(mode="json")["args"])
                if declaration.name == "propose_pages":
                    if client_data_read(ctx.deps.identity.root_run_id):
                        # RF-18 review round 2: this run read the client's data (capabilities/web/outbound), and propose_pages
                        # fetches the site (robots.txt and the sitemap too): refused before any request, as web_fetch is
                        return ToolOutcome(kind=OutcomeKind.NO_EFFECT_FAILURE, receipt=None,
                            model_result=json.dumps({"error": CLIENT_DATA_READ}, ensure_ascii=False), artifact_refs=(),
                            usage=None)
                    if discovery is None:
                        raise ValueError("Knowledge discovery is not configured")
                    plan = await discovery.propose_pages(args.url, suggested=args.suggested)
                    # 05.59: this run's plan, kept in memory so its suggest_pages can refuse an address outside it.
                    identity = ctx.deps.identity
                    discovery.remember((identity.principal.client_id, identity.principal.tenant_id, identity.run_id),
                                       [page["url"] for page in plan["pages"]])
                    return json.dumps(plan, ensure_ascii=False)
                if declaration.name == "remove_source":
                    result = await service.remove_source(args.index, args.source_id, selection=args.selection, deps=ctx.deps)
                elif declaration.name == "ingest_pages":
                    result = await service.ingest_pages(args.index, args.urls, selection=args.selection,
                        deps=ctx.deps, embedder=embedder)
                else:
                    result = await service.ingest_document(args.index, args.artifact_id, selection=args.selection,
                        deps=ctx.deps, embedder=embedder)
                # Keep host authority and internal attempt details out of model results.
                projection = {key: result[key] for key in (
                    "job_id", "index_name", "state", "pages_read", "pages_skipped", "chunks", "tokens", "cost")}
                if "outline" in result:     # 05.59 (b): what was read, built in code from the text (hosts/knowledge.py)
                    projection["outline"] = result["outline"]
                if (result.get("selection") or {}).get("internal_columns"):   # P69: the names cut out, never a value
                    projection["internal_columns"] = result["selection"]["internal_columns"]
                if (result.get("selection") or {}).get("replaces_name"):     # P70: the source this upload took the place of
                    projection["replaced"] = result["selection"]["replaces_name"]
                if "removed" in result:                                      # P70: the source deleted and its chunk count
                    projection["removed"] = result["removed"]
                return ToolOutcome(kind=OutcomeKind.SUCCESS, receipt={"job_id": result["job_id"], "state": result["state"]},
                    model_result=json.dumps(projection, ensure_ascii=False), artifact_refs=(), usage=None)
            return execute
        tools.append(Tool.from_schema(implementation(spec, model), name=spec.name,
            description=("Propose a bounded page tree; suggested ticks are advisory." if spec.name == "propose_pages"
                else "Delete only the one knowledge source this authenticated client chose to remove, with all its chunks."
                if spec.name == "remove_source"
                else "Ingest only this authenticated client's exact selected sources into knowledge."),
            json_schema=model.model_json_schema(), takes_ctx=True))
    toolset = FunctionToolset(tools)
    fixtures = tuple(KnowledgeLostResponseFixture(spec, toolset.call_tool, service, embedder)
        for spec in specs if spec.effect is EffectClass.WRITE_UNSAFE)
    return CapabilityParts(toolsets=(ToolsetBinding(toolset=toolset, specs=specs),), fixtures=fixtures)
