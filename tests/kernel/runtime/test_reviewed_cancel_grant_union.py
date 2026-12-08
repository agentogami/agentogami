"""03.13 x 03.30: an Ask never acquires admitted handler lifetime."""
import pytest

from agentogami.kernel.dispatch.cancellation import _CURRENT
from agentogami.kernel.dispatch.capability import KernelToolCapability
from test_session_grants import grant_decision, grant_rig, start_human
from test_dispatch_admission import resume


@pytest.mark.postgres
def test_session_grant_fallback_ask_does_not_own_admitted_completion(runtime_db, monkeypatch):
    rig, authority = grant_rig(runtime_db, monkeypatch)
    observed = []
    ask = KernelToolCapability._ask

    async def observe(service, *args):
        signal = _CURRENT.get()
        assert signal is not None
        observed.append(signal.admitted)
        return await ask(service, *args)
    monkeypatch.setattr(KernelToolCapability, "_ask", observe)
    run_id = start_human(rig)
    assert observed == [False]
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run_id})
    assert operation["status"] == "awaiting_approval"
    assert rig.probe.looked == []
    assert rig.result(run_id).unresolved_operations == ()
    grant_decision(rig, authority, run_id)
    resume(rig, run_id)
    assert rig.result(run_id).status.value == "completed"
    assert len(rig.probe.looked) == 2 and observed == [False]
