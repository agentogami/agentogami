"""05.20 / product-ux4: fixed scaffold test declaration, dispatched as EXECUTE.

Source paths, interpreter and executable program come from the trusted host.
The native body cannot execute code or publish machine truth (I3, I14).
"""
from pydantic import BaseModel, ConfigDict, Field

from agentogami.contracts import ApprovalWhen, EffectClass, ToolBinding, ToolSpec
from agentogami.capabilities.exec.runner import execution_asks, execution_conditions


class TestScaffold(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)
    task: str = Field(min_length=1)
    name: str = Field(pattern=r'^[a-z][a-z0-9_]{0,63}$')
    version: int = Field(ge=1)


def make_tool(*, timeout_s):
    async def test_scaffold(action, context):
        """Run the tests of a tool scaffold you proposed (name and version as propose_domain_tool returned) in a sandbox, with
        the platform's own test runner. Use the task propose_domain_tool's result names: your workbench needs no card; on a
        task the client approved, the client approves each run. When the tests pass the platform registers it as the module
        propose_domain_tool named, for set_tool, with no client card."""
        raise RuntimeError('test_scaffold requires trusted execution dispatch')
    test_scaffold._agentogami_ordered_writer = True   # A run writes its outputs to the task's files (exec/runner.py)
    return ToolBinding(spec=ToolSpec(name='test_scaffold', version='1', input_model=TestScaffold,
        effect=EffectClass.EXECUTE, scopes=('tools.execute',),
        # Asks unless the host's facts say a pure tool on the workbench (hosts/task_execution.py)
        approval=ApprovalWhen(predicate=execution_asks),
        resolve_preconditions=execution_conditions,
        resolve_resource=lambda args, context: 'exec:task:' + args.task,
        timeout_s=timeout_s, untrusted=True), fn=test_scaffold)
