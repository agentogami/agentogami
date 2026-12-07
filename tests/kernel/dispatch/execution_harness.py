"""03.22's real trusted binding for pre-admission dispatch tests.

Reuse test_execution_boundary.py:test_i14_guard_routes_admitted_execute_to_backend_and_never_native_body.
No host process runs; any backend invocation is recorded for the caller to reject.
"""
from agentogami.contracts import ExecLimits, ExecRequest, ExecResult
from agentogami.kernel.dispatch.execution import _ExecutionBinding


class _Backend:
    def __init__(self):
        self.calls = []

    async def run(self, request, limits):
        self.calls.append((request, limits))
        return ExecResult(op_id=request.op_id, exit_code=0, stdout_excerpt="offline execution",
                          stderr_excerpt="", truncated=False, timed_out=False, scratch_files=(), journal_ref="journal-1")

    async def result(self, op_id):
        self.calls.append(op_id)
        return None


def trusted_execution(tool_name):
    # Exact reviewed I14 fixture limits and deterministic isolated request shape.
    limits = ExecLimits(cpus=1.0, memory_bytes=64, max_processes=1, wall_time_s=5.0, output_bytes=1024)
    return _ExecutionBinding(_Backend(), "isolated", limits, {
        tool_name: lambda action: ExecRequest(op_id=action.prepared.op_id, image_digest="sha256:" + "0" * 64,
            argv=("report",), files=(), scratch_quota_bytes=0, egress_hosts=()),
    }, "test")
