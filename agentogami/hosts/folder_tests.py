"""(the lean designer, p14): `load_agent` runs a folder tool's own tests itself.

In the live run lean9-uc09-p14-d-r1 a tool took three calls to switch on (load_agent stages it and says "not tested yet", the
designer calls test_scaffold, then load_agent again), five times in one run. Here the host does the middle step for the designer,
with THAT tool: for each folder tool whose staged version has no passing run, `test_scaffold` is called through dispatch as a child
of the brain's one `load_agent` operation (`kernel/dispatch/code_bridge.child_call`, the nesting run_exam's steps and run_code's
script calls use), with its own operation row, policy decision, execution scope, sandbox journal and receipt. So nothing changes in
what a pass means: the engine records it from the finished sandbox run (hosts/scaffold_execution.py `_publish`: the
`sandbox_tests_passed` event and the content-addressed module), never from what the brain or this module says (invariant 2), and the
build card binds the module's code by its hash as before. A child that would need a card is refused by dispatch
(`approval_required`) and the tool simply waits, as it did before this change.
"""
from __future__ import annotations

import asyncio
import hashlib
import json


class FolderToolTests:
    """load_agent's host for one run's person (bound in hosts/brain_designer_tools)."""

    def __init__(self, identity):
        self.identity = identity
        self._plan = {}

    async def run(self, task, waiting) -> dict:
        """{tool name: the child's result, or 'not run: <reason>'} for each (name, version) of `waiting`, tested one after another
        on the workbench `task` (the folder reader's own, never the model's)."""
        from agentogami.contracts import GuardViolation
        from agentogami.kernel.dispatch.code_bridge import current_execution
        outer = current_execution()
        if (outer.action.prepared.tool != 'load_agent' or outer.ctx.deps.identity.principal != self.identity.principal
                or outer.ctx.deps.identity.run_id != self.identity.run_id or outer.ctx.tool_manager is None):
            raise GuardViolation('load_agent lacks its own live dispatch invocation')
        if outer.poll_task is None:
            outer.poll_task = asyncio.current_task()   # the one task that makes this operation's child calls
        out = {}
        for name, version in sorted(waiting.items()):
            args = {'task': task, 'name': name, 'version': version}
            try:
                out[name] = await self._child(outer, f'test:{name}:v{version}', 'test_scaffold', args)
            except Exception as error:   # noqa: BLE001  the tool keeps waiting, as before; its finding names the call to make
                out[name] = f'not run: {type(error).__name__}'
        return out

    async def _child(self, outer, step, tool, args):
        """test_scaffold called through dispatch as a child of this load_agent operation. The call id is fixed by the parent
        operation and the step, so a replay of load_agent replays its children."""
        from pydantic_ai.messages import ToolCallPart
        from agentogami.kernel.dispatch.code_bridge import child_call
        call_id = 'folder-' + hashlib.sha256(f'{outer.action.prepared.op_id}:{step}'.encode()).hexdigest()[:32]
        self._plan[call_id] = (tool, json.loads(json.dumps(args)))
        ctx = outer.ctx
        with child_call(outer, call_id, tool, self._verify(outer), self._decide(outer), allowed=True):
            call = ToolCallPart(tool, args, call_id)
            validated = await ctx.tool_manager.validate_tool_call(call, wrap_validation_errors=False)
            return await ctx.tool_manager.execute_tool_call(validated, wrap_validation_errors=False)

    def _verify(self, outer):
        """Dispatch's frontier for a child (`code_bridge.child_frontier`): the call is the one this load_agent planned, for its own
        person, while it is live; never a call the model or anyone else named."""
        from agentogami.contracts import GuardViolation

        async def verify(uow, principal, prepared, spec):
            planned = self._plan.get(prepared.call_key[1])
            args = prepared.model_dump(mode='json')['args']
            if (not outer.active or principal != self.identity.principal or planned is None or planned[0] != prepared.tool
                    or prepared.call_key[0] != self.identity.run_id or args != planned[1]):
                raise GuardViolation('load_agent child call differs from its plan')
        return verify

    def _decide(self, outer):
        """The policy decision of a child, as dispatch makes it for the model's own call of that tool (an Ask is refused: a child
        never opens or consumes a card), as run_exam's (hosts/brain_exam.py)."""
        from agentogami.kernel.policy.evaluation import evaluate
        kernel, deps = outer.kernel, outer.ctx.deps

        async def decide(prepared, spec):
            return evaluate(deps.identity, prepared, scope=deps.scope, tool=spec, policy=kernel.policy)
        return decide
