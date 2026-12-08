"""Reusable I14 checks (03.22; design 7.3/8.3/10.3 and scenario 13).

The caller supplies its real composition/run adapter, not a second reference
kernel. The repository's adapter uses the existing Postgres Rig with a fake
ExecutionBackend and an adversarial native body. No command runs on the host.
"""

from agentogami.contracts import SpecRejected


def check_execute_isolation(make_case):
    """Check missing/local binding refusals and admitted isolated execution.

    ``make_case(mode, environment)`` returns a host adapter with check/start,
    approve/resume, scoped state_rows/operations, result/events, executions,
    native_calls, admission_observations and token_counts methods. Each case
    owns its data. Backends supplied by a client declaration are never trusted.
    """
    for mode, environment in ((None, "dev"), (None, "prod"), ("local", "test"), ("local", "prod")):
        case = make_case(mode, environment)
        report = case.check()
        assert not report.ok
        assert any(r.rule == "execute" and r.where == "tools.run_script" for r in report.refusals)
        try:
            case.start()
        except SpecRejected:
            pass
        else:
            raise AssertionError("EXECUTE without an allowed trusted backend was composed")
        assert case.state_rows("operations") == case.state_rows("approvals") == []
        assert case.executions() == case.native_calls() == []

    for mode in ("isolated", "local"):  # local is explicit, and only dev permits it
        case = make_case(mode, "dev")
        assert case.check().ok
        run_id = case.start()
        assert case.result(run_id).status.value == "waiting_approval"
        assert case.executions() == case.native_calls() == []
        [pending] = case.operations(run_id)
        assert pending["status"] == "awaiting_approval"
        assert pending["resource_key"] == "exec:task:report"
        case.approve(run_id)
        case.resume(run_id)
        [(request, limits)] = case.executions()
        [(admitted, approval, reservation, action)] = case.admission_observations()
        assert admitted["status"] == "admitted" and admitted["op_id"] == request.op_id == pending["op_id"]
        assert approval["status"] == "consumed" and action.approval_id == approval["approval_id"]
        assert reservation["status"] == "held" and reservation["held"] == 19
        assert action.generation == admitted["generation"] and action.prepared.args == {"name": "report"}
        assert request.argv == ("report", "report") and limits.wall_time_s == 2.0
        assert limits.memory_bytes == 64 and limits.cpus == 1.0 and limits.max_processes == 1
        assert request.egress_hosts == () and request.files == ()
        assert case.native_calls() == []
        [settled] = case.operations(run_id)
        assert settled["status"] == "succeeded"  # nonzero process exit never proves no effect
        assert settled["receipt"]["destination"]["exit_code"] == 7
        assert settled["receipt"]["model_result"]["stdout_excerpt"] == "report completed"
        assert case.result(run_id).status.value == "completed"
        assert case.token_counts() == (1, 1)
        assert len([e for e in case.events(run_id) if e["type"] == "operation.attempt"]) == 1
