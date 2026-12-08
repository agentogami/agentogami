"""A real unresolved child write keeps its paid hold and parent allocation."""
import pytest

from agentogami.contracts import ApprovalNever, LookupIndeterminate, ToolCost, ToolOutcome
from agentogami.testing.census import ToolCensus
from agentogami.testing.fakes.connector import FakeConnector
from agentogami.testing.reference.writes import DESTINATION
from execute_harness import spec
from test_delegate_lost_response import native_loss
from test_dispatch_admission import write_fixture

pytestmark = pytest.mark.postgres


def test_delegate_native_unresolved_child_lookup_preserves_actual_write_holds(runtime_db, monkeypatch):
    import ask_probe_tools
    observer = ToolCensus()
    destination = FakeConnector("WRITE_UNSAFE")
    destination.lose_next_responses()

    async def child_write(action, context):
        checked = DESTINATION.get()
        if checked is None:
            observer.ran("probe.write", action)
        receipt = await (checked or destination).send(dict(action.prepared.args), key=action.idempotency_key)
        return ToolOutcome.success(receipt=receipt, model_result=receipt)

    declaration = ask_probe_tools.write.spec.model_copy(update={
        "approval": ApprovalNever(), "cost": ToolCost(per_call=19)})
    monkeypatch.setattr(ask_probe_tools, "write", ask_probe_tools.write.model_copy(update={
        "spec": declaration, "fn": child_write,
        "fixtures": (write_fixture(declaration, child_write, {"key": "0"}, "probe:0", {"key": "0"}),)}))
    probe, report, rig = runtime_db.run(lambda engine: native_loss(runtime_db, engine,
        child_agent=spec(tools=("ask_probe_tools",), profile="act"), child_tool="probe.write",
        timeout_s=3.0, observer=observer))
    assert len(probe.lookup_answers) == 1 and isinstance(probe.lookup_answers[0], LookupIndeterminate)
    assert isinstance(probe.terminal_lookup, LookupIndeterminate)
    assert [kind for kind, key in probe.calls] == ["send", "lookup"]
    assert probe.witnesses == [] and len(probe.children) == 1
    [child] = probe.children
    assert report.mismatches() == []
    assert report.invocations == {"delegate": 1, "probe.write": 1}
    assert len(destination.effects) == len(destination.calls) == 1
    # The child's one model call settled 80 micro-units out of its allocation;
    # the remaining capacity and the uncertain 19-unit write stay held.
    assert report.child_spend[child] == 80
    assert report.allocations[child] == ("held", 1_999_920, None)
    assert report.root_held == 1_999_920 and report.child_held[child] == 19
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": report.root_run_id})
    [child_operation] = runtime_db.rows("operations", "run_id=:r", {"r": child})
    assert operation["status"] == child_operation["status"] == "unknown"
    [hold] = runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": child})
    assert (hold["status"], hold["held"], hold["actual"]) == ("held", 19, None)
