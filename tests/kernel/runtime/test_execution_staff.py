"""04.59b: an authenticated end user is not authenticated client staff."""
import pytest
from execution_backend_harness import ExecutionCase
from agentogami.contracts import NotFound

pytestmark = pytest.mark.postgres


def test_internal_approval_requires_client_staff(runtime_db):
    case = ExecutionCase(runtime_db, "isolated", client_staff=False)
    run = case.start()
    with pytest.raises(NotFound):
        case.approve(run)
    assert case.approvals(run)[0]["status"] == "pending"
    assert case.backend.calls == []
    from dataclasses import replace
    original = case.authority.current
    async def staff(*args):
        identity = await original(*args)
        return None if identity is None else replace(identity, client_staff=True)
    case.authority.current = staff
    case.approve(run)
    case.resume(run)
    assert case.operations(run)[0]["status"] == "succeeded"
    assert len(case.backend.calls) == 1


def test_execution_staff_revoked_after_decision_cannot_be_consumed(runtime_db):
    from dataclasses import replace
    case = ExecutionCase(runtime_db, "isolated")
    original = case.authority.current
    is_staff = True
    async def staff(*args):
        identity = await original(*args)
        return None if identity is None else replace(identity, client_staff=is_staff)
    case.authority.current = staff
    run = case.start()
    case.approve(run)
    is_staff = False
    case.resume(run)
    assert case.operations(run)[0]["status"] == "rejected"
    assert case.approvals(run)[0]["status"] == "approved"
    assert case.backend.calls == []
