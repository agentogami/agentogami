"""04.40: shipped stores enter only the real compose/dispatch guarded path."""
import asyncio
from types import ModuleType
import sys

import httpx
import pytest
from sqlalchemy import Column, Integer, MetaData, Table, Text
from pydantic_ai.usage import UsageLimits

from agentogami.contracts import AgentSpec, CapabilityParts, EffectClass, GuardViolation, SpecRejected, ToolBinding, ToolOutcome
from agentogami.kernel.compose import Composer, load_deploy
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.kernel.state.namespaces import StoreTable
from agentogami.testing.census import Text as Reply
from compose_harness import DEV_YAML, EXAMPLE, RecordingEmit, ToolCallCensus, ToolUse, dev_secrets, fixed_ceiling, make_budget, run_deps
from test_capability_assembly import PartsDescriptor, _spec, _tool_spec
from task_assembly_harness import task_config, task_ports


@pytest.mark.postgres
def test_namespace_store_is_shipped_only_and_bound_to_the_redeemed_call(compose_db,monkeypatch,tmp_path):
    from agentogami.capabilities.tasks.descriptor import descriptor
    observed=[]; retained=[]
    md=MetaData()
    table=Table("ns_assembly",md,Column("id",Text,primary_key=True),Column("client_id",Text),Column("tenant_id",Text),
        Column("subject_id",Text),Column("revision",Integer),Column("value",Text),schema="cap_tasks")
    original_build = descriptor.build
    def build(ctx):
        native = original_build(ctx)
        assert ctx.store is not None
        retained.append(ctx.store)
        with pytest.raises(GuardViolation): _=ctx.store.current
        async def read(action,tool_ctx):
            observed.append(ctx.store.current)
            async with ctx.store.transaction() as tx:
                retained.append(tx)
                assert await tx.list("items",equal={},limit=1) == ()
                with pytest.raises(GuardViolation): await tx.insert("items",{"id":"read-attack","value":"bad"})
                async def inherited():
                    with pytest.raises(GuardViolation): await tx.get("items","guess")
                await asyncio.create_task(inherited())
            return ToolOutcome.success(model_result="empty")
        return native.model_copy(update={"tools": native.tools + (
            ToolBinding(spec=_tool_spec("cap.store",scopes=frozenset()),fn=read),)})
    monkeypatch.setattr(descriptor, "build", build)
    census=ToolCallCensus("anthropic",[ToolUse("cap.store"),Reply("done")])
    run=compose_db.seed_run()
    async def go(engine):
        async with engine.begin() as conn: await conn.run_sync(md.create_all)
        units=SqlUnitOfWorkFactory(engine)
        from budget_harness import fence_check
        kwargs=dict(client_id="c1",deploy=load_deploy(DEV_YAML),units=units,budget=make_budget(RecordingEmit()),
            secrets=dev_secrets(),ceiling=fixed_ceiling(["cap.store"]),client_root=EXAMPLE,fence=fence_check,
            catalog={"tasks":"agentogami.capabilities.tasks.descriptor:descriptor"},http_client=httpx.AsyncClient(transport=census),
            capability_tables={"tasks":{"items":StoreTable(table,"id")}})
        task_ports(kwargs, config=task_config(), artifact_root=tmp_path / "artifacts")
        made=Composer(**kwargs)
        raw=_spec("tasks").model_dump(mode="json")
        raw.update(profile="act", capabilities={"tasks":task_config()})
        assembled=await made.assemble(await made.register(AgentSpec.model_validate(raw)))
        # The native context reader compares the entire stored principal, not
        # just its owner id. This seeded run has no grants; cap.store needs none.
        deps=run_deps(run,assembled.ceiling,scopes=())
        async with units(run.scope) as uow:
            assert deps.identity.principal == (await uow.runs.get(run.run_id)).principal
        await assembled.engine.run("hi",deps=deps,usage_limits=UsageLimits(count_tokens_before_request=False))
        assert len(observed)==1 and observed[0].principal.subject_id == "u1" and observed[0].session_id == run.session_id
        with pytest.raises(GuardViolation): _=retained[0].current
        with pytest.raises(GuardViolation): await retained[1].get("items","guess")
        async with engine.connect() as conn: assert not (await conn.execute(table.select())).all()
        # Same id on a custom descriptor cannot obtain a table store.
        custom=PartsDescriptor("tasks",lambda ctx: (observed.append(ctx.store) or CapabilityParts()))
        other=ModuleType("custom_namespace_probe"); other.descriptor=custom
        monkeypatch.setitem(sys.modules,other.__name__,other)
        made._catalog={"tasks":other.__name__+":descriptor"}
        with pytest.raises(SpecRejected, match="tasks require trusted host preparation"):
            await made.assemble(await made.register(_spec("tasks")))
        assert custom.calls == 0, "an unrelated Tasks descriptor must be refused before receiving any store"
    compose_db.run(go)
