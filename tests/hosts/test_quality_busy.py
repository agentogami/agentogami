"""Review MAJOR-2 of reference run 9's hang fix: a retryable busy never fails an evaluation.

The bounds of (15) (a busy resource waits 2 s, then a retryable busy error) make contention a refusal. An
evaluation must wait it out, never count it as a failure (`MAX_DRIVE_FAILURES`), and its target-build read must never
wait for the workspace writer while a unit holds the policy or task-controls lock (`current_revision`'s rule).
"""
from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentogami.contracts import Principal, PrincipalKind
from agentogami.hosts.product import ProductServices
from agentogami.hosts.quality_scan import QualityEvaluationScan
from agentogami.hosts.quality_starter import QualityCaseStarter
from agentogami.kernel.state.advisory import LockBusy

GATE_S = 10.0


def _who(client_id):
    return Principal(client_id=client_id, tenant_id="t1", subject_id="u1", kind=PrincipalKind.USER,
                     scopes=frozenset({"tasks.write", "workspace.evaluate"}))


def _scan(now):
    scan = QualityEvaluationScan.__new__(QualityEvaluationScan)
    scan.kernel = SimpleNamespace(clock=lambda: now)
    scan.products, scan.http_client, scan._every_s = None, None, 5.0
    scan._tasks, scan._failures, scan._reasons = {}, {}, {}
    return scan


@pytest.mark.parametrize("refusal", ["lock", "writer"])
def test_a_busy_drive_is_deferred_and_never_counts_toward_the_failure_limit(monkeypatch, refusal):
    """A drive that meets a busy lock (`LockBusy`) or a busy workspace writer (`WorkspaceBusy`) waits a short delay and
    keeps its failure count, so contention can never make the scanner give up on a job (MAX_DRIVE_FAILURES).
    Plant: busy counted as a drive failure (the code before this fix): `_failures` reaches 1."""
    from brain.ext.workspace import WorkspaceBusy
    import agentogami.hosts.quality_driver as quality_driver
    error = LockBusy() if refusal == "lock" else WorkspaceBusy()

    class Driver:
        def __init__(self, *args, **kwargs):
            pass

        async def run(self, **kwargs):
            raise error

    monkeypatch.setattr(quality_driver, "QualityEvaluationDriver", Driver)
    now = datetime(2026, 10, 22, tzinfo=timezone.utc)
    scan = _scan(now)
    scan._failures["job-1"] = (3, None)   # earlier real failures stay counted, never reset or raised by a busy
    asyncio.run(scan._drive(SimpleNamespace(evaluation_id="job-1"), False))
    count, not_before = scan._failures["job-1"]
    assert count == 3, scan._failures
    assert not_before is not None and 0 < (not_before - now).total_seconds() <= scan._every_s
    assert "job-1" not in scan._reasons


def test_the_target_build_read_inside_a_locked_unit_never_waits_for_the_workspace_writer(tmp_path: Path):
    """Inside a unit holding the policy and task-controls locks (`QualityCaseStarter.current`), the build read only
    tries the workspace writer: a held writer is refused at once as the typed `LockBusy` (which the gateway retries and
    the scanner defers), never waited for 2 s + 2 s while those locks are held. Plant: the bounded wait of `_build`."""
    who = _who("c-qb-" + tmp_path.name[-8:])
    products = ProductServices(tmp_path)
    workspace_id = products.create(who)
    store = products.owned(who, workspace_id)
    starter = QualityCaseStarter.__new__(QualityCaseStarter)
    starter.closing, starter.products = False, products
    starter.scope = SimpleNamespace(workspace_id=workspace_id)
    starter.source = SimpleNamespace(client=SimpleNamespace(root=tmp_path))
    holding, release = threading.Event(), threading.Event()

    def note_write():
        with store.writer(workspace_id):
            holding.set()
            release.wait(GATE_S)

    holder = threading.Thread(target=note_write, daemon=True)
    holder.start()
    assert holding.wait(GATE_S)
    try:
        started = time.monotonic()
        with pytest.raises(LockBusy):
            starter._build(who, wait=False)
        waited = time.monotonic() - started
    finally:
        release.set()
        holder.join(GATE_S)
    assert waited < 0.5, waited
