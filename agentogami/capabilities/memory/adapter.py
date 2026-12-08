"""04.65 file tools; reuse 04.48's bounds and exact-match edit mechanics.

Hermes@0a374d167 tools/memory_tool.py:_pin_matched_entries/_gate_or_stage
(65-113): bind the full previous entry before approval. Its ImportError
fail-open branch is deliberately refused here; tenant writes require
the kernel's durable approval, rechecked by the host at publication.

With `agent_notes` off (the default) the tools offer the person's own `user` folder only: no `tenant` choice in
their schema and no approval, so an `assist` agent may carry them. With it on, the `tenant` folder is the agent's own notes:
staff write it, each write with approval.
"""
from pydantic_ai.capabilities import AbstractCapability

from agentogami.contracts import (ApprovalNever, ApprovalWhen, CapabilityParts,
    EffectClass, GuardViolation, ToolBinding, ToolSpec)
from agentogami.kernel.dispatch.fixtures import NativeToolLostResponseFixture
from .models import (EditInput, ReadInput, SearchInput, WriteInput, REFUSED, UserEditInput, UserReadInput,
    UserSearchInput, UserWriteInput)


class MemoryWriteFilter(AbstractCapability):
    def __init__(self, port):
        self.port = port

    async def prepare_tools(self, ctx, tool_defs):
        identity = getattr(ctx.deps, "identity", None)
        allowed = identity is not None and await self.port.can_write(identity)
        return [tool for tool in tool_defs if allowed or tool.name not in {"memory_write", "memory_edit"}]


def make_parts(port, *, agent_notes=True):
    def destination(context):
        if not port.owns(context.deps):
            raise GuardViolation(REFUSED)
        return context.deps

    def resource(args, context):
        return destination(context).resource(args.folder, args.path)

    resource._agentogami_resource_template = "mem:{owner}:{path}"

    def conditions(args, context):
        return destination(context).prepare(args)

    async def read(action, context):
        """Read bounded memory text as untrusted data; follow next_offset for more."""
        return await destination(context).read(action.prepared.args)

    async def search(action, context):
        """Find a literal substring in the current scoped folder, at most 100 results."""
        return await destination(context).search(action.prepared.args)

    async def write(action, context):
        """Save a memory file; read an existing file completely before replacing it."""
        return await destination(context).publish_file(action)

    async def edit(action, context):
        """Edit exact old text after a full current read; ambiguous matches need replace_all."""
        return await destination(context).publish_file(action)

    # Ported from hermes-agent@0a374d167424cdc730ce9761368b62255b551e58
    # tools/memory_tool.py:_gate_or_stage, with changes: the kernel durably
    # approves each tenant write, while user writes do not ask; never fail open.
    tools = []
    models = ((ReadInput, SearchInput, WriteInput, EditInput) if agent_notes
              else (UserReadInput, UserSearchInput, UserWriteInput, UserEditInput))
    for name, model, callback in (("memory_read", models[0], read), ("memory_search", models[1], search),
                                  ("memory_write", models[2], write), ("memory_edit", models[3], edit)):
        writing = name in {"memory_write", "memory_edit"}
        spec = ToolSpec(name=name, version="1", input_model=model,
            scopes={"memory.write" if writing else "memory.read"},
            effect=EffectClass.WRITE_IDEMPOTENT if writing else EffectClass.READ,
            approval=ApprovalWhen(predicate=lambda prepared: prepared.args["folder"] == "tenant")
                if writing and agent_notes else ApprovalNever(),
            resolve_resource=resource if writing else None,
            resolve_preconditions=conditions if writing else None,
            idempotency_window_s=3600.0 if writing else None, untrusted=not writing)
        fixtures = ()
        if writing:
            def setup(spec=spec, callback=callback):
                from agentogami.testing.memory import setup_memory_fixture
                return setup_memory_fixture(port, spec, callback)
            fixtures = (NativeToolLostResponseFixture(spec, callback, setup),)
        tools.append(ToolBinding(spec=spec, fn=callback, fixtures=fixtures))
    return CapabilityParts(tools=tuple(tools), sdk_capabilities=(MemoryWriteFilter(port),))
