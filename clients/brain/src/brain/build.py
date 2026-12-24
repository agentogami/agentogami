"""Governed build declaration and original native callback (spec 03 section 4.4).

The destination implementation is separate from its lazy test-fixture wiring,
so trusted host services never depend on the client-facing tool API.
"""
from __future__ import annotations

import asyncio

from agentogami.api import ALWAYS, EffectClass, ToolOutcome, ToolSpec, tool
from brain.build_destination import BrainBuildDestination, BuildArgs, BuildReceipt
from brain.ext.workspace import WorkspaceError


def _destination(ctx) -> BrainBuildDestination:
    from brain.bound_services import _BoundBrain
    if isinstance(ctx.deps, _BoundBrain):
        return ctx.deps.build
    if not isinstance(ctx.deps, BrainBuildDestination):
        raise WorkspaceError("brain build destination is not bound by the authenticated host")
    return ctx.deps


async def _lookup(key, ctx):
    return await asyncio.to_thread(_destination(ctx).lookup, key)


async def _execute(action, ctx):
    return await _destination(ctx).execute_async(action)


BUILD_RESOURCE_TEMPLATE = "brain:workspace:{id}"


def _resource(args, ctx):
    return BUILD_RESOURCE_TEMPLATE.format(id=_destination(ctx).bound_workspace(args.workspace_id))


_resource._agentogami_resource_template = BUILD_RESOURCE_TEMPLATE


build_agent = tool(ToolSpec(
    name="brain.build_agent", version="1", input_model=BuildArgs,
    scopes=("workspace.build",), effect=EffectClass.WRITE_RECONCILABLE, approval=ALWAYS,
    resolve_resource=_resource,
    resolve_preconditions=lambda args, ctx: _destination(ctx).preconditions(_destination(ctx).bound_workspace(args.workspace_id), args.spec_hash, args.retire_tests),
    describe=lambda args: f"Build approved proposal {args.spec_hash}" + ("" if args.workspace_id is None else f" in workspace {args.workspace_id}"),
    describe_context=lambda args, preconditions, ctx: _destination(ctx).describe(args, preconditions),
    lookup_outcome=_lookup,
))(_execute)


def _lost_response_setup():
    # Lazy: importing a tool declaration must never create a workspace/host.
    from brain.tests.build_setup import setup
    return setup()


from agentogami.api import NativeToolLostResponseFixture

build_agent = build_agent.model_copy(update={"fixtures": (
    NativeToolLostResponseFixture(build_agent.spec, _execute, _lost_response_setup),
)})


from brain.tool_text import describe  # noqa: E402  (p11 rules live in the description)
describe(build_agent)
