"""Recovery uses compose's actual SDK toolsets and dispatch's existing guards.

No model call, reconstructed tool body, callback scanner, or alternate registry.
PydanticAI's public toolset lifecycle/validation APIs preserve adapter arguments.
"""
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass

from pydantic import AliasPath
from pydantic_ai import RunContext
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.toolsets import CombinedToolset
from pydantic_ai.usage import RunUsage
from pydantic_core import PydanticUndefined

from agentogami.contracts import GuardViolation
from agentogami.kernel.dispatch.prepare import _DeclaredArguments, canonical_args, canonical_json


@dataclass
class RecoveryBinding:
    kernel: object
    ctx: object
    call: object
    spec: object
    args: dict
    handler: object

    async def invoke(self, prepared, deps, admitted):
        return await self.kernel._invoke_attempt(self.ctx, self.call, self.handler,
            (self.ctx.run_id, self.call.tool_call_id), prepared, deps, self.args, self.spec, admitted,
            completions=[])

    async def observe(self, prepared, deps, admitted):
        return await self.kernel._lookup_attempt(self.ctx, self.call,
            (self.ctx.run_id, self.call.tool_call_id), prepared, deps, self.args, self.spec, admitted)


@asynccontextmanager
async def recovery_binding(composer, spec_ref, run, operation, deps):
    if run.spec_hash != spec_ref.spec_hash or run.client_id != spec_ref.client_id:
        raise GuardViolation("recovery spec differs from admitted run")
    assembled = await composer.assemble(spec_ref)
    composer.check(assembled.engine)
    built = composer._entry(assembled.engine)
    kernel = built.kernel
    spec = kernel.registry.resolve(operation.tool)
    if spec is None or spec.version != operation.tool_version or spec.effect is not operation.effect:
        raise GuardViolation("recovery tool binding changed")
    ctx = RunContext(deps=deps, model=built.model, usage=RunUsage(), agent=assembled.engine,
                     run_id=run.run_id, tool_call_id=operation.tool_call_id,
                     tool_name=operation.tool, tool_call_approved=True)
    toolset = kernel.get_wrapper_toolset(CombinedToolset(list(assembled.engine.toolsets)))
    toolset = await toolset.for_run(ctx)
    async with toolset:
        toolset = await toolset.for_run_step(ctx)
        tools = await toolset.get_tools(ctx)
        tool = tools.get(operation.tool)
        if tool is None:
            raise GuardViolation("recovery tool is not present in the guarded composition")
        raw = operation.model_dump(mode="json")["args"]
        # Stored arguments use serialization aliases. Reuse dispatch's declared
        # reconstruction instead of treating canonical JSON as fresh SDK input.
        declared = _DeclaredArguments.for_model(spec.input_model)
        typed = declared.reconstruct(raw)
        args = deepcopy(raw)
        # Native from_schema tools retain their input keys and omitted defaults;
        # contributed SDK tools store typed children in that same mapping. Reuse
        # the declared lookup paths without renaming keys or adding absent fields.
        values = ([(((name,),), value) for name, value in dict(typed.root).items()]
                  if declared.lookups is None else
                  [(paths, getattr(typed, name)) for name, paths in declared.lookups])
        values.extend((((name,),), value) for name, value in (typed.model_extra or {}).items())
        for paths, value in values:
            for path in paths:
                stored = AliasPath(*path).search_dict_for_path(raw)
                if stored is PydanticUndefined:
                    continue
                # A native JSON child can retain validation aliases instead of
                # a typed child's serialization aliases. Keep it verbatim then.
                if canonical_json(canonical_args({"value": value})) == canonical_json({"value": stored}):
                    parent = args
                    for key in path[:-1]:
                        parent = parent[key]
                    parent[path[-1]] = value
                break
        # Preparation normally materializes computed-field caches before minting
        # the token's storage snapshot. Both guards must see that same lifecycle.
        if canonical_json(canonical_args(args)) != canonical_json(raw):
            raise GuardViolation("recovery arguments differ from admitted operation")
        async def handler(arguments):
            return await toolset.call_tool(operation.tool, arguments, ctx, tool)
        yield RecoveryBinding(kernel, ctx, ToolCallPart(operation.tool, raw, operation.tool_call_id),
                              spec, args, handler)
