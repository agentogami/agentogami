"""03.22 / I14: even a live admitted token cannot authorize a host EXECUTE body."""

import asyncio

import pytest
from pydantic_ai import RunContext, Tool
from pydantic_ai.toolsets import FunctionToolset
from pydantic_ai.usage import RunUsage

from agentogami.contracts import AuthorizedAction, EffectClass, GuardViolation
from agentogami.contracts import ExecLimits, ExecRequest, ExecResult
from agentogami.kernel.dispatch import GuardToolset, prepare
from agentogami.kernel.dispatch.capability import _authorized
from agentogami.kernel.dispatch.ledger import TokenBinding, TokenLedger
from agentogami.kernel.dispatch.execution import _ExecutionBinding
from agentogami.testing.fakes.model import ScriptedModel
from test_registry_guard import _identity, _spec


def test_i14_guard_never_falls_back_to_native_body_without_backend():
    calls = []

    async def host_body(q: str):
        calls.append(q)
        return "host body executed"

    async def go():
        identity = _identity()
        spec = _spec("run_script").model_copy(update={"effect": EffectClass.EXECUTE})
        prepared = prepare(identity, spec, tool_call_id="execute-call", args={"q": "report"})
        ledger = TokenLedger()
        ctx = RunContext(deps=None, model=ScriptedModel([]), usage=RunUsage(),
                         run_id="sdk-run", tool_call_id="execute-call")
        ledger.mint((ctx.run_id, ctx.tool_call_id), TokenBinding(prepared, identity.principal,
                                                               spec.input_model, {"q": "report"}))
        inner = GuardToolset(FunctionToolset([Tool(host_body, name="run_script")]), ledger=ledger)
        outer = GuardToolset(inner, ledger=ledger, run_level=True)
        tools = await outer.get_tools(ctx)
        action = AuthorizedAction(prepared=prepared, approval_id="approved", reservation_id=None,
                                  idempotency_key=prepared.op_id, generation=1)
        with _authorized(action):
            with pytest.raises(GuardViolation, match="execution backend"):
                await outer.call_tool("run_script", {"q": "report"}, ctx, tools["run_script"])
        assert calls == []

    asyncio.run(go())


def test_i14_guard_routes_admitted_execute_to_backend_and_never_native_body():
    host_calls, backend_calls = [], []

    async def host_body(q: str):
        host_calls.append(q)
        return "unsafe host fallback"

    class Backend:
        async def run(self, req, limits):
            backend_calls.append((req, limits))
            return ExecResult(op_id=req.op_id, exit_code=7, stdout_excerpt="report", stderr_excerpt="",
                              truncated=False, timed_out=False, scratch_files=(), journal_ref="journal-1")

        async def result(self, op_id):
            return None

    async def go():
        identity = _identity()
        spec = _spec("run_script").model_copy(update={"effect": EffectClass.EXECUTE})
        prepared = prepare(identity, spec, tool_call_id="execute-call", args={"q": "report"})
        limits = ExecLimits(cpus=1.0, memory_bytes=64, max_processes=1, wall_time_s=5.0, output_bytes=1024)
        execution = _ExecutionBinding(Backend(), "isolated", limits, {
            "run_script": lambda action: ExecRequest(op_id="client-supplied", image_digest="sha256:" + "0" * 64,
                argv=("report", action.prepared.args["q"]), files=(), scratch_quota_bytes=0, egress_hosts=()),
        }, "dev")
        ledger = TokenLedger()
        ctx = RunContext(deps=None, model=ScriptedModel([]), usage=RunUsage(),
                         run_id="sdk-run", tool_call_id="execute-call")
        ledger.mint((ctx.run_id, ctx.tool_call_id), TokenBinding(prepared, identity.principal,
            spec.input_model, {"q": "report"}, execution_bound_s=2.0))
        inner = GuardToolset(FunctionToolset([Tool(host_body, name="run_script")]), ledger=ledger,
                             execution=execution)
        outer = GuardToolset(inner, ledger=ledger, run_level=True, execution=execution)
        tools = await outer.get_tools(ctx)
        action = AuthorizedAction(prepared=prepared, approval_id="approved", reservation_id=None,
                                  idempotency_key=prepared.op_id, generation=1)
        with _authorized(action):
            result = await outer.call_tool("run_script", {"q": "report"}, ctx, tools["run_script"])
        assert host_calls == []
        [(request, admitted_limits)] = backend_calls
        assert request.op_id == prepared.op_id and request.argv == ("report", "report")
        assert admitted_limits == limits.model_copy(update={"wall_time_s": 2.0})
        assert result.kind.value == "success"  # a nonzero exit never proves no effect
        assert result.receipt["exit_code"] == 7
        with pytest.raises(GuardViolation, match="no dispatch token"):
            await outer.call_tool("run_script", {"q": "report"}, ctx, tools["run_script"])
        assert len(backend_calls) == 1

    asyncio.run(go())
