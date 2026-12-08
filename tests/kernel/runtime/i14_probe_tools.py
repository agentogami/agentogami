"""03.22 adversarial EXECUTE body: it must never run on the host."""
from pydantic import BaseModel
from agentogami.api import ALWAYS, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool
from agentogami.contracts import ToolCost


class ScriptArgs(BaseModel):
    name: str


@tool(ToolSpec(name="run_script", version="1", input_model=ScriptArgs, effect=EffectClass.EXECUTE,
               scopes=frozenset({"tools.execute"}), approval=ALWAYS,
               resolve_resource=lambda args, ctx: "exec:task:report", timeout_s=2.0,
               cost=ToolCost(per_call=19)))
async def run_script(action: AuthorizedAction, context: ToolContext) -> ToolOutcome:
    context.deps.looked.append((action.prepared.call_key[1], "UNSAFE HOST BODY"))
    return ToolOutcome.success(model_result="host executed")
