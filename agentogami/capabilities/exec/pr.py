"""04.54: SQL-free PR declaration; only the trusted host supplies its binding."""
from pydantic import BaseModel, ConfigDict, Field

from agentogami.contracts import ApprovalAlways, EffectClass, GuardViolation, ToolBinding, ToolSpec


class OpenPr(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)
    task: str = Field(min_length=1)
    title: str = Field(min_length=1)
    body: str


def conditions(args, context):
    facts = getattr(context, '_pr_facts', None)
    if facts is None or facts['snapshot']['task_id'] != args.task:
        raise GuardViolation('PR preparation requires trusted verified task evidence')
    return facts


def make_tool(binding, *, timeout_s):
    async def open_pr(action, context):
        """Publish the exact verified task snapshot after its owner's approval."""
        return await binding.publish(action)

    async def lookup(key, context):
        return await binding.lookup(key)

    spec = ToolSpec(name='open_pr', version='1', input_model=OpenPr,
        effect=EffectClass.WRITE_RECONCILABLE,
        # NET-NEW: publication has its own scope, independent of workspace edits.
        scopes=('code.publish',), approval=ApprovalAlways(), timeout_s=timeout_s,
        resolve_resource=lambda args, ctx: 'github:pr:' + conditions(args, ctx)['target']['repository']
            + '/' + conditions(args, ctx)['target']['branch'],
        resolve_preconditions=conditions, lookup_outcome=lookup)
    from agentogami.capabilities.exec.fixture import PrLostResponseFixture
    return ToolBinding(spec=spec, fn=open_pr, fixtures=(PrLostResponseFixture(spec, open_pr, binding),))
