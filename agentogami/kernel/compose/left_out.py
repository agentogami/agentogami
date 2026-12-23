"""D-895: the parts of a draft a try leaves out, as tools that run nothing.

A try of an unbuilt draft (hosts/draft_trial.py, hosts/agent_trial.py) runs in the made-up test world, where some parts of a design
cannot run: a connection, an MCP server, the web, a tool that changes something, a helper agent. The draft keeps each of their tools
with its own declaration (name, arguments, effect, approval, scopes), so the draft's agent meets the surface it will have when it is
built and a write still waits for its approval (D-842). Only the body is replaced: it answers one fixed sentence and does nothing.
Dispatch classifies, authorises and records the call as any other.

`Composer(_left_out=)` takes this object; only `open_kernel(_draft_trial=)` passes one (hosts/wiring.py)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agentogami.contracts import EffectClass, ToolBinding, ToolOutcome, ToolSpec
from agentogami.kernel.compose.mcp import generate_tool_specs
from agentogami.kernel.dispatch.fixtures import LostResponseDeclaration

__all__ = ['LEFT_OUT', 'LeftOutParts']

LEFT_OUT = {'error': 'left_out_of_this_try',
            'message': 'This part does not run in a try: nothing ran and nothing was sent. Say what you would have used it for and go '
                       'on without its result.'}


@dataclass(frozen=True)
class LeftOutFixture(LostResponseDeclaration):
    """A left-out write reaches no destination, so there is no response to lose; compose still asks each write for one."""
    spec: ToolSpec
    callback: Any


def left_out_tool(spec: ToolSpec, body=None, description: str | None = None) -> ToolBinding:
    """The binding of `spec` whose call runs nothing. `body`: the function it replaces, whose description and declaration marks (a
    connector write's rule is found by them) it keeps. A call that does nothing costs nothing and reads no precondition."""
    spec = spec.model_copy(update={'cost': None, 'resolve_preconditions': None})

    async def call(action, context):
        return ToolOutcome.no_effect_failure(model_result=dict(LEFT_OUT))
    call.__dict__.update({name: value for name, value in getattr(body, '__dict__', {}).items() if name.startswith('_agentogami_')})
    call.__doc__ = description or getattr(body, '__doc__', None) or spec.name
    return ToolBinding(spec=spec, fn=call, fixtures=() if spec.effect is EffectClass.READ else (LeftOutFixture(spec, call),))


@dataclass(frozen=True)
class LeftOutParts:
    """What one try leaves out: module tools by name, MCP servers by id, capabilities by id, and the helpers."""
    tools: frozenset[str] = frozenset()
    servers: frozenset[str] = frozenset()
    capabilities: frozenset[str] = frozenset()
    helpers: bool = False

    def modules(self, bindings) -> tuple[ToolBinding, ...]:
        return tuple(left_out_tool(tool.spec, tool.fn) if tool.spec.name in self.tools else tool for tool in bindings)

    def server(self, server_id, allow) -> tuple[ToolBinding, ...]:
        """The tools of a server from the design's own list: the server is never asked."""
        specs = generate_tool_specs(server_id, allow, ask_every_call=True)
        return tuple(left_out_tool(spec, description=f'The tool "{raw}" of the connected server {server_id}.')
                     for raw, spec in specs.items())

    def parts(self, parts: dict) -> dict:
        """`parts` with each left-out capability's tools replaced; what else it contributes to a request is only its instructions."""
        result = {}
        for capability_id, contribution in parts.items():
            if capability_id in self.capabilities:
                tools = [left_out_tool(tool.spec, tool.fn) for tool in contribution.tools]
                for binding in contribution.toolsets:
                    made = getattr(binding.toolset, 'tools', None) or {}
                    tools += [left_out_tool(spec, description=getattr(made.get(spec.name), 'description', None)) for spec in binding.specs]
                contribution = type(contribution)(tools=tuple(tools), instructions=contribution.instructions)
            result[capability_id] = contribution
        return result

    def delegate(self, delegated, sdk_tool):
        """The helpers' one tool, which starts no run."""
        if delegated is None or not self.helpers:
            return delegated
        declaration, tool, _ = delegated
        binding = left_out_tool(declaration, description=tool.description)
        made = sdk_tool(binding)   # compose registers this tool's own function as the callback
        return binding.spec, made, tuple(LeftOutFixture(binding.spec, made.function) for _ in binding.fixtures)
