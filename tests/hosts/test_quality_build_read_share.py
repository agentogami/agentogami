"""G3 run 6 B1: 85 `busy refusal: lock=workspace-writer mode=exclusive waited_ms=0 where=agentogami.hosts.quality_starter:_build`
lines during the two self-tests, while the brain's run had already completed (eval 1 began 13 s after it).

Root cause: the committed-build read (`QualityCaseStarter._build`) takes the workspace writer EXCLUSIVELY to read, and one
evaluation runs up to four case attempts at once (P37), each with its own starter reading the build at every admission,
turn, bind and finish. So the holder the try-lock (`_build(wait=False)`) met was almost always a sibling attempt's
own read, not a write. A read now shares the result of a read that already HOLDS the writer (the state cannot change while
it holds it, so that result is the current build at a point inside the caller's call); a held writer that is not such a
read is still refused at once (test_quality_busy.py), and nothing is cached past the holder's release.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from clients.brain.test_asgi_brain import brain_client  # noqa: F401  (fixture)
from test_api import no_network  # noqa: F401  (fixture)
from test_quality_driver import brain_api_db  # noqa: F401  (fixture)

from agentogami.contracts import Principal, PrincipalKind
from agentogami.hosts import quality_starter
from agentogami.hosts.product import ProductServices
from agentogami.hosts.quality_starter import QualityCaseStarter

GATE_S = 10.0


def _who(client_id):
    return Principal(client_id=client_id, tenant_id="t1", subject_id="u1", kind=PrincipalKind.USER,
                     scopes=frozenset({"tasks.write", "workspace.evaluate"}))


def _starter(products, workspace_id, root):
    starter = QualityCaseStarter.__new__(QualityCaseStarter)
    starter.closing, starter.products = False, products
    starter.scope = SimpleNamespace(workspace_id=workspace_id)
    starter.source = SimpleNamespace(client=SimpleNamespace(root=root))
    return starter


def _busy(caplog):
    return [r for r in caplog.records if r.getMessage().startswith("busy refusal:") and "quality_starter:_build" in r.getMessage()]


def test_a_try_read_beside_a_sibling_read_holding_the_writer_shares_its_result_without_a_busy(tmp_path: Path, monkeypatch,
                                                                                                 caplog):
    """Plant: drop the shared in-flight read; the second `_build(wait=False)` is refused `LockBusy` with one busy line."""
    who = _who("c-qs-" + tmp_path.name[-8:])
    products = ProductServices(tmp_path)
    workspace_id = products.create(who)
    inside, release, reads = threading.Event(), threading.Event(), []
    manifest = {"spec": {"name": "built"}, "spec_ref": "ref-1"}

    def blocking_read(store, wid, principal, status, *, client_root):
        reads.append(wid)
        inside.set()
        assert release.wait(GATE_S)
        return {}, "ref-1", manifest
    from agentogami.hosts import committed_build
    monkeypatch.setattr(committed_build, "read_committed_build", blocking_read)
    monkeypatch.setattr(quality_starter, "AgentSpec", SimpleNamespace(model_validate=lambda spec: dict(spec)))
    monkeypatch.setattr(quality_starter, "proof_of", lambda m: "proof-" + m["spec_ref"])
    first, second = _starter(products, workspace_id, tmp_path), _starter(products, workspace_id, tmp_path)
    got = {}
    holder = threading.Thread(target=lambda: got.setdefault("first", first._build(who)), daemon=True)
    holder.start()
    assert inside.wait(GATE_S)
    def try_read():
        try:
            got["second"] = second._build(who, wait=False)
        except Exception as error:  # noqa: BLE001 - the red run shows the refusal
            got["second"] = error
    joiner = threading.Thread(target=try_read, daemon=True)
    caplog.set_level(logging.DEBUG, logger="brain.ext.workspace")
    joiner.start()
    # release the holder once the sibling is waiting on its read (or has already answered, as before the fix)
    deadline = time.monotonic() + GATE_S
    while joiner.is_alive() and time.monotonic() < deadline and not any(
            flight.joined for flight in getattr(quality_starter, "_BUILD_FLIGHTS", {}).values()):
        joiner.join(0.01)
    release.set()
    holder.join(GATE_S)
    joiner.join(GATE_S)
    assert got.get("second") == ("ref-1", {"name": "built"}, "proof-ref-1"), got
    assert got["first"] == got["second"]
    assert reads == [workspace_id], "the sibling read the build once and shared it"
    assert not _busy(caplog), [r.getMessage() for r in _busy(caplog)]
    # nothing is kept after the holder released the writer: the next read reads again
    assert first._build(who, wait=False)[0] == "ref-1" and len(reads) == 2


def test_a_try_read_that_meets_a_held_writer_warns_nobody_and_a_read_that_waited_still_does(tmp_path: Path, caplog):
    """A self-test's admissions only try the writer (`wait=False`): each refused try is deferred or retried by the platform and
    nobody waits on it, yet each one wrote a warning. It is a debug line now; a bounded wait that ran out is what a person or a
    caller sees, and it still warns."""
    import fcntl
    import os

    from brain.ext.workspace import WorkspaceBusy
    from agentogami.kernel.state.advisory import LockBusy

    who = _who("c-qt-" + tmp_path.name[-8:])
    products = ProductServices(tmp_path)
    workspace_id = products.create(who)
    starter = _starter(products, workspace_id, tmp_path)
    fd = os.open(products.owned(who, workspace_id)._find(workspace_id) / ".writer.lock", os.O_RDWR | os.O_CREAT)
    caplog.set_level(logging.DEBUG, logger="brain.ext.workspace")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(LockBusy):
            starter._build(who, wait=False)
        assert [record.levelno for record in _busy(caplog)] == [logging.DEBUG]
        caplog.clear()
        with pytest.raises(WorkspaceBusy):
            starter._build(who)
        assert [record.levelno for record in _busy(caplog)] == [logging.WARNING]
    finally:
        os.close(fd)


@pytest.mark.postgres
@pytest.mark.usefixtures('attack_checks_on')   # The platform pack's six cases fill the first wave
def test_a_twelve_case_evaluation_four_at_once_meets_no_busy_build_read(brain_api_db, brain_client, tmp_path, caplog):
    """The measurement: the 12-case evaluation of test_quality_parallel (four attempts at once, no brain writes) counts the
    busy lines of the build read (the measurement is printed as BUSY_BUILD_READS)."""
    from test_quality_parallel import Probe, _transport
    from test_quality_driver import _case, _driver_fixture
    from test_brain_mounting_union import _serve
    from test_quality_starter import _published
    from agentogami.hosts import quality_judge
    from agentogami.testing.db import run_async
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)
    cases = [_case(f'c{index}', {'answer': 'Done'}) for index in range(6)]
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=cases, settings={})
    probe = Probe(want=4, settle=0.0, slow_gate=3.0)
    caplog.set_level(logging.DEBUG, logger="brain.ext.workspace")

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=_transport(probe)) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            assert report.phase == 'completed' and report.report['totals']['of'] == 12
            assert probe.first_peak == 4
    try:
        run_async(scenario())
    finally:
        monkeypatch.undo()
    busy = _busy(caplog)
    print(f"BUSY_BUILD_READS={len(busy)}")
    # What may remain is by design: a try-read under the policy lock beside a waiting read that has not yet got the
    # writer (it may be queued behind a real writer) tries once itself and may meet the writer held. Measured: 7 before the
    # shared read; 0 or 1 after (seven runs: 0, 0, 0, 0, 1, 1, 0).
    assert len(busy) <= 2, f"{len(busy)} busy build reads: " + "; ".join(r.getMessage() for r in busy[:3])
