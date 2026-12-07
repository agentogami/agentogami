"""B1 (03.07; design 13.3): durable approval survives a real worker kill."""

from agentogami.testing.faults.harness import KILLED


def check_approval_survives_kill(kernel):
    """Exercise stored decisions through the host and both dispatch guards."""
    try:
        run = kernel.start("refund order o-1", script=[("refund_order", {"order_id": "o-1"})])
        paused = kernel.wait(run.run_id)
        assert paused.status == "waiting_approval"
        (approval,) = paused.pending_approvals
        assert kernel.effects("refund_order") == 0
        assert kernel.kill_worker() == KILLED
        kernel.restart_worker()
        kernel.decide(approval, "approved", reviewer="reviewer-1")
        result = kernel.wait(run.run_id)
        assert result.status == "completed", (result, kernel.operations(run.run_id))
        assert kernel.effects("refund_order") == 1
        (operation,) = kernel.operations(run.run_id)
        assert operation.status == "succeeded"
        assert operation.dispatch_token_checked
        assert operation.admission_observed_before_effect
        assert operation.approval_status == "consumed"
        assert operation.attempts == 1
        assert kernel.kill_worker() == KILLED
        kernel.restart_worker()
        assert kernel.wait(run.run_id).status == "completed"
        assert kernel.effects("refund_order") == 1
        assert kernel.operations(run.run_id) == (operation,)
    finally:
        kernel.close()


def check_approval_binding(kernel, binding):
    """B2 (03.10): exact stored action and current host authority, actual effects.

    The host's deployment source implements CurrentAuthority, including
    trusted role membership. A bearer principal or a request body cannot grant it.
    Integrity tampering is refused by resume's earlier guard; version replacement
    is boot-superseded. Neither may be weakened to reach admission artificially.
    """
    from agentogami.contracts import GuardViolation

    try:
        run = kernel.start("refund order o-1", script=[("refund_order", {"order_id": "o-1"})])
        paused = kernel.wait(run.run_id)
        assert paused.status == "waiting_approval"
        (approval_id,) = paused.pending_approvals
        original = kernel.approval(approval_id)
        assert kernel.effects("refund_order") == 0
        assert kernel.kill_worker() == KILLED

        if binding == "version":
            kernel.tamper("version", approval_id)
            kernel.restart_worker()
            assert kernel.wait(run.run_id).status == "completed"
            assert kernel.approval(approval_id).status.value == "superseded"
            assert kernel.operations(run.run_id)[0].status == "rejected"
        else:
            if binding in {"requester", "reviewer"}:
                kernel.tamper(binding, approval_id)
                # The token authenticates, but current trusted membership lost
                # its required scope/role. A caller-supplied grant is a 422.
                assert kernel.decision_response(approval_id).status_code == 404
                assert kernel.decision_response(approval_id, extra={"roles": ["supervisor"]}).status_code == 422
                assert kernel.approval(approval_id) == original
                kernel.revoked = None
            kernel.decide(approval_id, "approved", reviewer="reviewer-1", resume=False)
            approved = kernel.approval(approval_id)
            assert approved.status.value == "approved" and approved.decided_by == "reviewer-1"

            if binding == "double":
                assert kernel.decision_response(approval_id).status_code == 409
                assert kernel.approval(approval_id) == approved
                kernel.restart_worker()
            elif binding == "resumes":
                records = kernel.resume_from_two_processes(run.run_id)
                assert len({row["pid"] for row in records}) == 2
            elif binding == "args":
                kernel.tamper("args", approval_id)
                try:
                    kernel.request_resume(run.run_id)
                except GuardViolation as error:
                    assert "stored approval digest" in str(error)
                else:
                    raise AssertionError("changed stored arguments were accepted by resume")
                assert kernel.approval(approval_id) == approved
                assert kernel.operations(run.run_id)[0].status == "awaiting_approval"
            else:
                kernel.tamper(binding, approval_id)
                kernel.restart_worker()

            if binding != "args":
                assert kernel.wait(run.run_id).status == "completed"
                (operation,) = kernel.operations(run.run_id)
                assert operation.status == ("succeeded" if binding in {"double", "resumes"} else "rejected")

        (operation,) = kernel.operations(run.run_id)
        executed = binding in {"double", "resumes"}
        assert kernel.effects("refund_order") == (1 if executed else 0)
        assert operation.attempts == (1 if executed else 0)
        if executed:
            assert len([event for event in kernel.outbox(run.run_id) if event["type"] == "approval.decided"]) == 1
            assert operation.approval_status == "consumed"
            assert operation.dispatch_token_checked and operation.admission_observed_before_effect
        else:
            assert operation.approval_status != "consumed"
    finally:
        kernel.close()
