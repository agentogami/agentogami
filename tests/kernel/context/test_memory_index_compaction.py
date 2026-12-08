"""04.66: actual governed compaction reincludes the frozen host index."""
import asyncio
import sys
from pathlib import Path

import pytest
from pydantic_ai import RunContext
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters
from pydantic_ai.usage import RunUsage
from sqlalchemy import select, update

from brain.ext.workspace import WorkspaceStore
from agentogami.hosts.auth import Authenticator
from agentogami.hosts.memory import MemoryHost
from agentogami.kernel import compose
from agentogami.kernel.context.pairs import PairIntegrity
from agentogami.kernel.context.tail import RequestTail
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.testing.census.models import CensusTransport, Text
from budget_harness import NOW
from compose_harness import RecordingEmit, fixed_ceiling, make_budget, run_deps
from test_compaction import _build_context, _seed_history, _summarizer, _summary, _turns

# Reuse the context tests' existing runtime harness import pattern.
_RUNTIME = str(Path(__file__).resolve().parents[1] / "runtime")
if _RUNTIME not in sys.path:
    sys.path.insert(0, _RUNTIME)
from runtime_harness import Ports, make_runtime  # noqa: E402


@pytest.mark.postgres
def test_memory_index_survives_real_governed_projection_without_reread(context_db, tmp_path):
    db = context_db
    run = db.seed_run()
    messages = _turns(19_000)
    _seed_history(db, run, messages)
    transport = CensusTransport("anthropic", [Text(_summary("Compacted history with the original objective."))])

    async def go(engine):
        units = SqlUnitOfWorkFactory(engine)
        deps = run_deps(run, await fixed_ceiling()(None), scopes={"memory.read"})
        async with units(run.scope) as uow:
            current = await uow.runs.get(run.run_id)
            scope = current.scope.model_copy(update={"allowed_tools": current.scope.allowed_tools | {"memory_read"}})
            await uow.session.execute(update(tables.runs).where(tables.runs.c.run_id == run.run_id)
                .values(principal=deps.identity.principal.model_dump(mode="json"), scope=scope.model_dump(mode="json")))
        authority = Authenticator((), identities=[CurrentIdentity(deps.identity.principal, frozenset())])
        store = WorkspaceStore(tmp_path)
        runtime = make_runtime(engine, Ports(), clock=lambda: NOW)
        async with units(run.scope) as uow:
            live = await runtime.fence(uow, run.fence)
            assert live.principal == deps.identity.principal
            assert (live.run_id, live.session_id, live.root_run_id, live.parent_run_id, live.generation) == (
                deps.identity.run_id, deps.identity.session_id, deps.identity.root_run_id,
                deps.identity.parent_run_id, deps.identity.generation)
        port = MemoryHost(store, units=units, fence=runtime.fence, authority=authority, clock=runtime.clock)
        principal = deps.identity.principal
        original = await asyncio.to_thread(store.memory_commit, principal, "user", "MEMORY.md", "frozen preference",
            expected_version=None, key="frozen", run_id=run.run_id, check=lambda: None)
        frozen = await port.index(deps.identity, ())
        await asyncio.to_thread(store.memory_commit, principal, "user", "MEMORY.md", "later preference",
            expected_version=original["version"], key="later", run_id=run.run_id, check=lambda: None)
        model = _summarizer(units, transport, make_budget(RecordingEmit()))
        processor = compose.build_compaction(_build_context(model), units=units, window=100_000, clock=lambda: NOW)
        ctx = RunContext(deps=deps, model=model, usage=RunUsage(), run_id="memory-compaction")
        captured = []
        async def capture(request):
            captured.extend(request.messages)
            return ModelResponse(parts=[TextPart("captured")])
        async def tail(request):
            return await RequestTail(volatile=port.index).wrap_model_request(ctx, request_context=request, handler=capture)
        async def pairs(request):
            return await PairIntegrity().wrap_model_request(ctx, request_context=request, handler=tail)
        request = ModelRequestContext(model=model, messages=messages, model_settings=None,
                                      model_request_parameters=ModelRequestParameters())
        await processor.wrap_model_request(ctx, request_context=request, handler=pairs)
        assert captured[0].metadata.get("agentogami_history_projection"), "the test must perform real persisted compaction"
        # A request whose summary is made now states the client's state again after the
        # summary, in its message, and the projection keeps it, so every request on that summary sends the same bytes
        assert isinstance(captured[0], ModelRequest)
        assert frozen in [part.content for part in captured[0].parts if isinstance(part, UserPromptPart)]
        assert "later preference" not in frozen
        async with units(run.scope) as uow:
            records = (await uow.session.execute(select(tables.history_projections).where(
                tables.history_projections.c.run_id == run.run_id))).mappings().all()
        assert len(records) == 1 and "frozen preference" not in records[0]["summary"]
        assert frozen in [text for _, text in records[0]["stated"]["items"]], "what the summary's request stated again is kept"
    db.run(go)
