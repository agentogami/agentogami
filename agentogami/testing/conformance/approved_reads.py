"""03.21 / B9: design 8.4 and 13.3, approved READ crash and truthful replay."""
import hashlib
import json
import os

from agentogami.testing.faults.harness import KILLED


def check_approved_read_recovery(case, *, successful_result):
    """The adapter supplies real host approvals, hard kill and production scan.

    The first call fails durably after worker loss; its exact SDK call replays
    that result. A new SDK call cannot borrow the consumed approval. Both failed
    and successful outcomes are bounded and audited before provider continuation.
    """
    interrupted = "Approved read interrupted; a new call needs approval"

    try:
        run_id, waiting = case.start_read()
        assert waiting.status.value == "waiting_approval"
        [approval_id] = waiting.pending_approvals
        initial = case.snapshot(run_id)
        [original] = initial["operations"]
        assert original["status"] == "awaiting_approval" and original["admitted_at"] is None
        assert original["approval_id"] == approval_id
        assert case.body_calls() == []
        assert len(case.provider_requests()) == 1

        case.decide(approval_id, "approved", reviewer="reviewer-1")
        assert case.kill_inside_read() == KILLED
        killed = case.snapshot(run_id)
        [admitted] = killed["operations"]
        [consumed] = killed["approvals"]
        [entered] = case.body_calls()
        assert entered["kind"] == "entered" and entered["pid"] != os.getpid()
        assert entered["op_id"] == admitted["op_id"] == original["op_id"]
        assert entered["approval_id"] == consumed["approval_id"] == approval_id
        assert entered["tool_call_id"] == admitted["tool_call_id"] == original["tool_call_id"]
        assert consumed["status"] == "consumed" and admitted["status"] == "admitted"
        assert admitted["receipt"] is None and admitted["completed_at"] is None
        assert len(case.provider_requests()) == 1
        assert not [event for event in killed["outbox_events"] if event["type"] in {"operation.outcome", "tool.audited"}]

        passes = case.scan()
        assert passes.live.recovered == () and len(passes.expired.recovered) == 1
        assert passes.expired.recovered[0][0] == run_id
        recovered = case.snapshot(run_id)
        [failed] = recovered["operations"]
        assert recovered["runs"][0]["status"] == "interrupted"
        assert failed["op_id"] == admitted["op_id"] and failed["status"] == "failed"
        assert failed["receipt"] == {"version": 1, "destination": None,
                                     "model_result": interrupted, "omitted": {}}
        assert recovered["approvals"] == killed["approvals"]
        assert case.body_calls() == [entered]  # scanner never calls this approved read again
        assert len(case.provider_requests()) == 1  # continuation is explicit
        first_events = [event for event in recovered["outbox_events"] if event["op_id"] == failed["op_id"]]
        for kind in ("operation.admitted", "operation.attempt", "operation.outcome", "tool.audited"):
            assert len([event for event in first_events if event["type"] == kind]) == 1
        assert [event for event in first_events if event["type"] == "operation.outcome"][0]["payload"] == {
            "status": "failed", "kind": "no_effect_failure"}

        again = case.resume_read(run_id)
        assert again.status.value == "waiting_approval"
        [new_approval_id] = again.pending_approvals
        assert new_approval_id != approval_id
        repeated = case.snapshot(run_id)
        [new] = [operation for operation in repeated["operations"] if operation["op_id"] != failed["op_id"]]
        assert new["tool_call_id"] != failed["tool_call_id"]
        assert new["approval_id"] == new_approval_id and new["status"] == "awaiting_approval"
        assert new["admitted_at"] is None and new["receipt"] is None
        assert case.body_calls() == [entered], "new call ran before its new approval"
        [continuation] = case.provider_requests()[-1]["returns"]
        assert continuation["op_id"] == failed["op_id"]
        assert continuation["content"] == [{"text": interrupted, "type": "text"}], continuation
        assert continuation["status"] == "failed" and continuation["receipt"] == failed["receipt"]
        # Keep the checkpointed first ToolReturn and every earlier message byte-for-byte.
        history = repeated["messages"]
        assert interrupted in json.dumps([message["payload"] for message in history])

        case.decide(new_approval_id, "approved", reviewer="reviewer-1")
        finished = case.execute()
        requests = case.provider_requests()
        assert all(row["audit_count"] == row["outcome_count"] == 1
                   for request in requests for row in request["returns"]), requests
        assert finished.status.value == "completed", finished
        final = case.snapshot(run_id)
        [succeeded] = [operation for operation in final["operations"] if operation["op_id"] == new["op_id"]]
        assert succeeded["status"] == "succeeded"
        assert succeeded["approval_id"] == new_approval_id
        [new_approval] = [approval for approval in final["approvals"] if approval["approval_id"] == new_approval_id]
        assert new_approval["status"] == "consumed"
        receipt = succeeded["receipt"]
        assert len(json.dumps(receipt, ensure_ascii=False).encode()) <= 64 * 1024
        assert receipt["model_result"] is None and receipt["destination"] == {"source": "payroll-1"}
        raw = json.dumps(successful_result, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        assert receipt["omitted"]["model_result"] == {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
        assert [operation for operation in final["operations"] if operation["op_id"] == failed["op_id"]] == [failed]
        assert [approval for approval in final["approvals"] if approval["approval_id"] == approval_id] == [consumed]
        # The relay may mark exported_at after a snapshot; the durable event
        # identity, payload, order and every other field must remain unchanged.
        def evidence(events):
            return [{key: value for key, value in event.items() if key != "exported_at"} for event in events]
        assert evidence([event for event in final["outbox_events"]
                         if event["op_id"] == failed["op_id"]]) == evidence(first_events)
        assert final["messages"][:len(history)] == history
        calls = case.body_calls()
        assert [call["kind"] for call in calls] == ["entered", "entered", "completed"]
        assert calls[1]["op_id"] == calls[2]["op_id"] == succeeded["op_id"]
        assert calls[1]["approval_id"] == calls[2]["approval_id"] == new_approval_id
        assert calls[1]["attempt_id"] != entered["attempt_id"]
        assert calls[1]["tool_call_id"] == succeeded["tool_call_id"]
        assert len(case.provider_requests()) == 3
        observations = case.provider_requests()[-1]["returns"]
        [success_observation] = [row for row in observations if row["op_id"] == succeeded["op_id"]]
        assert success_observation["status"] == "succeeded" and success_observation["receipt"] == receipt
        assert "<persisted-output>" in json.dumps(success_observation["content"])
        assert successful_result not in json.dumps(success_observation["content"])
        for operation in final["operations"]:
            for kind in ("operation.attempt", "operation.outcome", "tool.audited"):
                assert len([event for event in final["outbox_events"]
                            if event["op_id"] == operation["op_id"] and event["type"] == kind]) == 1
        return {"first_op": failed["op_id"], "first_approval": approval_id,
                "first_call": failed["tool_call_id"], "first_attempt": entered["attempt_id"],
                "first_status": failed["status"], "next_op": succeeded["op_id"],
                "next_approval": new_approval_id, "next_call": succeeded["tool_call_id"],
                "next_attempt": calls[1]["attempt_id"], "next_status": succeeded["status"],
                "body_entries": 2, "body_completions": 1, "provider_requests": 3,
                "success_receipt_bytes": len(json.dumps(receipt).encode()),
                "original_receipt_and_history_unchanged": True,
                "audits_and_outcomes_before_provider": True, "hard_kill": KILLED}
    finally:
        case.close()
