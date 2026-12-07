"""P22: two or more search_knowledge calls in one model response commit one citation set each.

The model issues parallel tool calls; every call is its own guarded call, so a citation
attaches to the call that made it, never to a sibling, and one call cannot fail the run
through another's context.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx
import pytest
from pydantic_ai.messages import ModelRequest, ToolReturnPart
from pydantic_ai.usage import UsageLimits

from agentogami.contracts import Passage
from agentogami.testing.census import Text

_TESTS = Path(__file__).resolve().parents[1]
for _folder in ("budget", "compose", "runtime", "capabilities"):
    sys.path.insert(0, str(_TESTS / ("capabilities" if _folder == "capabilities" else f"kernel/{_folder}")))

from compose_harness import ToolCallCensus, ToolUse, run_deps  # noqa: E402
from test_retrieval_rendering import citation_composer, citation_db, citation_spec  # noqa: E402,F401


class InterleavingBackend:
    """Each search waits until all `expected` calls are inside it, so the calls provably overlap (a dispatch that
    ran them one after another would time out here), then yields between the passages it returns."""

    def __init__(self, expected: int):
        self.expected, self.running, self.peak = expected, 0, 0
        self.all_in = asyncio.Event()

    async def search(self, query, *, scope, top_k):
        self.running += 1
        self.peak = max(self.peak, self.running)
        if self.running == self.expected:
            self.all_in.set()
        try:
            await asyncio.wait_for(self.all_in.wait(), timeout=10)
            for _ in range(5):
                await asyncio.sleep(0)
            return [Passage(id=f"{query}-{n}", source=f"manual/{query}/{n}", text=f"text {query} {n}",
                            score=0.9, tenant_id="a") for n in range(2)]
        finally:
            self.running -= 1

    async def fetch(self, passage_id, *, scope):
        return None


def _parallel(count):
    first, *rest = [ToolUse("search_knowledge", {"query": f"q{n}"}) for n in range(count)]
    return ToolCallCensus("anthropic", [ToolUse(first.name, first.args, also=tuple(rest)), Text("done")])


@pytest.mark.postgres
@pytest.mark.parametrize("count", [2, 4])
def test_parallel_searches_commit_each_calls_own_citations(citation_db, monkeypatch, tmp_path, count):
    backend = InterleavingBackend(count)
    wire = _parallel(count)
    run = citation_db.seed_run(tenant_id="a")

    async def go(engine):
        async with httpx.AsyncClient(transport=wire) as http:
            made = citation_composer(engine, backend, monkeypatch, http, tmp_path)
            assembled = await made.assemble(await made.register(citation_spec()))
            return await assembled.engine.run("retrieve", deps=run_deps(run, assembled.ceiling, scopes=()),
                                              usage_limits=UsageLimits(count_tokens_before_request=False))
    result = citation_db.run(go)
    assert backend.peak == count, "the calls must really run in parallel"
    returns = [part for m in result.all_messages() if isinstance(m, ModelRequest)
               for part in m.parts if isinstance(part, ToolReturnPart)]
    assert len(returns) == count and all("text q" in str(part.content) for part in returns)
    ids = ["toolu_census_0"] + [f"toolu_census_0_{n}" for n in range(1, count)]
    seen = {}
    for event in citation_db.events(run):
        if event["type"] == "citation.emitted":
            seen.setdefault(event["payload"]["tool_call_id"], []).append(
                (event["payload"]["source_id"], event["payload"]["tool"]))
    assert seen == {call_id: [(f"q{n}-0", "search_knowledge"), (f"q{n}-1", "search_knowledge")]
                    for n, call_id in enumerate(ids)}, "a citation must attach to the call that made it"
    types = [event["type"] for event in citation_db.events(run)]
    assert "run.failed" not in types and "segment.failed" not in types
