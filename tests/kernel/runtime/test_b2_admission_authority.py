"""03.10: approval expiry is checked after awaited current authority reads."""

from datetime import timedelta

import pytest
from sqlalchemy import update

from agentogami.contracts import ApprovalStatus
from agentogami.kernel.state import tables
from test_dispatch_admission import resume, write_rig
from test_runtime_approval_resume import decide

pytestmark = pytest.mark.postgres


def test_b2_expiry_during_current_reviewer_lookup_refuses_effect(runtime_db, monkeypatch):
    rig, authority = write_rig(runtime_db, monkeypatch, paid=True)
    first = rig.execute()
    assert first.error is None
    run_id = first.lease.run_id
    decide(rig, run_id, ApprovalStatus.APPROVED)
    expiry = rig.clock() + timedelta(seconds=5)
    runtime_db.execute(update(tables.approvals).where(tables.approvals.c.run_id == run_id).values(expires_at=expiry))
    original = authority.current
    reached = []

    async def delayed(client_id, tenant_id, subject_id):
        current = await original(client_id, tenant_id, subject_id)
        if subject_id == "reviewer":
            reached.append(subject_id)
            rig.clock.now = expiry
        return current

    monkeypatch.setattr(authority, "current", delayed)
    resume(rig, run_id)
    assert reached == ["reviewer"], "the admission authority boundary was never reached"
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    [approval] = runtime_db.rows("approvals", "run_id=:r", {"r": run_id})
    assert operation["status"] == "rejected", "expired approval was admitted after current authority returned"
    assert approval["status"] == "approved"
    assert rig.probe.looked == []
    assert not runtime_db.rows("reservations", "run_id=:r AND purpose='tool'", {"r": run_id})
    assert not [event for event in rig.events(run_id) if event["type"] == "operation.attempt"]


@pytest.mark.parametrize("subject", ["u1", "reviewer-1"])
def test_b2_unavailable_host_authority_refuses_decision_and_admission(pg_schema, monkeypatch, subject):
    """The actual host source failing cannot fall back to the token/run's grants."""
    from agentogami.hosts.auth import Authenticator
    from agentogami.testing.red_board import reference_kernel
    from agentogami.testing.reference.client.orders import ORDER_DESK

    kernel = reference_kernel(pg_schema, profile="act")
    original = Authenticator.current
    reached = []

    async def unavailable(source, client_id, tenant_id, subject_id):
        if subject_id == subject:
            reached.append(subject_id)
            raise OSError("test: authoritative identity source unavailable")
        return await original(source, client_id, tenant_id, subject_id)

    try:
        run = kernel.start("refund order o-1", script=[("refund_order", {"order_id": "o-1"})])
        (approval_id,) = kernel.wait(run.run_id).pending_approvals
        kernel.kill_worker()
        pending = kernel.approval(approval_id)
        with monkeypatch.context() as patch:
            patch.setattr(Authenticator, "current", unavailable)
            assert kernel.decision_response(approval_id).status_code == 404
        assert reached and kernel.approval(approval_id) == pending
        kernel.decide(approval_id, "approved", reviewer="reviewer-1", resume=False)
        reached.clear()

        async def execute(host_kernel):
            ORDER_DESK.get().engine = host_kernel.host.engine
            await host_kernel.runtime.resume(run.run_id, kernel.principal)
            [lease] = await host_kernel.runtime.claim("b2-source-unavailable", 1)
            await host_kernel.runtime.execute(lease)

        with monkeypatch.context() as patch:
            patch.setattr(Authenticator, "current", unavailable)
            kernel._drive(execute)
        assert reached == [subject], "the real host source was never checked at admission"
        [operation] = kernel.operations(run.run_id)
        assert operation.status == "rejected" and operation.approval_status == "approved"
        assert operation.attempts == kernel.effects("refund_order") == 0
    finally:
        kernel.close()
