"""03.23 actual capability contributions; EXECUTE reuses the I14 adversarial body."""

import i14_probe_tools
from runtime_probe_tools import LookArgs

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool
from agentogami.contracts import CapabilityParts
from agentogami.testing.fakes.capability import FakeDescriptor


@tool(ToolSpec(name="mode.workspace", version="1", input_model=LookArgs, effect=EffectClass.READ,
               scopes=frozenset({"tools.read"}), approval=NEVER))
async def workspace(action: AuthorizedAction, context: ToolContext) -> ToolOutcome:
    """Read a task workspace."""
    context.deps.looked.append((action.prepared.call_key[1], "workspace"))
    context.deps.census.ran("mode.workspace", action)
    return ToolOutcome.success(model_result="workspace data")


@tool(ToolSpec(name="mode.task", version="1", input_model=LookArgs, effect=EffectClass.READ,
               scopes=frozenset({"tools.read"}), approval=NEVER))
async def task(action: AuthorizedAction, context: ToolContext) -> ToolOutcome:
    """Read a task."""
    context.deps.looked.append((action.prepared.call_key[1], "task"))
    context.deps.census.ran("mode.task", action)
    return ToolOutcome.success(model_result="task data")


@tool(ToolSpec(name="mode.verify", version="1", input_model=LookArgs, effect=EffectClass.READ,
               scopes=frozenset({"tools.read"}), approval=NEVER))
async def verify(action: AuthorizedAction, context: ToolContext) -> ToolOutcome:
    """Read a verification result."""
    context.deps.looked.append((action.prepared.call_key[1], "verify"))
    context.deps.census.ran("mode.verify", action)
    return ToolOutcome.success(model_result="verification data")


@tool(ToolSpec(name="mode.workspace_notes", version="1", input_model=LookArgs, effect=EffectClass.READ,
               scopes=frozenset({"tools.read"}), approval=NEVER))
async def workspace_notes(action: AuthorizedAction, context: ToolContext) -> ToolOutcome:
    """Read ordinary notes; the name does not make this a task-workspace tool."""
    context.deps.looked.append((action.prepared.call_key[1], "notes"))
    context.deps.census.ran("mode.workspace_notes", action)
    return ToolOutcome.success(model_result="ordinary notes")


class ModeDescriptor(FakeDescriptor):
    def __init__(self, capability_id, *bindings):
        super().__init__(capability_id)
        self.bindings = bindings

    def build(self, ctx):
        return CapabilityParts(tools=self.bindings)


execution = ModeDescriptor("execution", workspace)
tasks = ModeDescriptor("tasks", task)
verification = ModeDescriptor("verification", verify)
# Neither this capability nor its tool is excluded merely for a similar name.
notes = ModeDescriptor("tasks-helper", workspace_notes)
# This owner is allowed in Chat: only the genuine EXECUTE effect excludes its tool.
commands = ModeDescriptor("commands", i14_probe_tools.run_script)

CATALOG = {descriptor.id: f"mode_probe_tools:{attribute}" for attribute, descriptor in (
    ("execution", execution), ("tasks", tasks), ("verification", verification),
    ("notes", notes), ("commands", commands),
)}
