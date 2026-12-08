"""04.53 trusted request adapter for dispatch's existing ExecutionBinding.

The host binds `request` to run_in_sandbox and uses this as its backend. It wraps
the existing DockerSandboxRunner; no local fallback, executor or retry exists.
"""
from agentogami.capabilities.exec.runner import RunInSandbox
from agentogami.contracts import ExecLimits, ExecRequest, GuardViolation
from agentogami.kernel.dispatch.capability import authorized_action


class TaskSandboxRunner:
    def __init__(self, backend, *, outputs, scratch_quota_bytes):
        self.backend, self.outputs, self.scratch_quota_bytes = backend, outputs, scratch_quota_bytes

    def request(self, action):
        args = RunInSandbox.model_validate(action.prepared.model_dump(mode='json')['args'])
        if action.prepared.tool != 'run_in_sandbox' or args.task != self.outputs.task:
            raise GuardViolation('sandbox request differs from its bound task')
        return ExecRequest(op_id=action.prepared.op_id, image_digest=self.outputs.image_digest,
            argv=tuple(args.argv), files=(), scratch_quota_bytes=self.scratch_quota_bytes,
            egress_hosts=tuple(action.prepared.preconditions.get('egress_hosts', ())))

    async def run(self, req, limits):
        action = authorized_action()
        if action is None or self.request(action) != req:
            raise GuardViolation('sandbox requires its current admitted request')
        active = self.outputs._live()
        principal = active[0].deps.identity.principal
        files = await self.outputs.manifest(principal, req)
        args = RunInSandbox.model_validate(action.prepared.model_dump(mode='json')['args'])
        bound = limits.wall_time_s if args.timeout_s is None else min(limits.wall_time_s, args.timeout_s)
        limits = ExecLimits.model_validate({**limits.model_dump(), 'wall_time_s': bound})
        try:
            return await self.backend.run(req.model_copy(update={'files': files}), limits)
        finally:
            self.outputs._inputs.pop(req.op_id, None)

    async def result(self, op_id):
        return await self.backend.result(op_id)

    async def _recover(self, op_id):
        return await self.backend._recover(op_id)
