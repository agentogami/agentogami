"""03.26 review: interrupt the actual proposal writer, then reopen it."""
import json
from types import SimpleNamespace

import pytest

from brain.build import BrainBuildDestination
from brain.proposal import BrainProposalDestination
from brain.ext.workspace import WorkspaceStore, WorkspaceError


def _action(key="one", prompt="new proposal", wid=None):
    return SimpleNamespace(idempotency_key=key, prepared=SimpleNamespace(
        tool="propose_spec", tool_version="1", resource_key=f"brain:workspace:{wid}:proposal",
        args={"spec": json.dumps({"v": 1, "toggles": {}, "system_prompt": prompt,
                                  "dials": {"max_cost_usd": 0.5}})}))


@pytest.mark.parametrize("phase", ["snapshot", "replacement", "receipt"])
def test_proposal_internal_crash_reopens_without_duplicate_effects(tmp_path, monkeypatch, phase):
    from brain.ext import workspace
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    store.write_file(wid, "design/proposed-spec.json", "old proposal", authority="brain")
    destination = BrainProposalDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))
    action = _action(wid=wid)
    changed = []
    real_emit, real_atomic, real_record = store._emit, workspace._atomic_write, store.record_event
    def emit(ws_id, event, payload):
        if event == "file_changed":
            changed.append(payload)
        return real_emit(ws_id, event, payload)
    monkeypatch.setattr(store, "_emit", emit)
    fired = []
    def atomic(path, content):
        result = real_atomic(path, content)
        if not fired and ((phase == "snapshot" and ".versions" in path.parts)
                          or (phase == "replacement" and path.name == "proposed-spec.json")):
            fired.append(True)
            raise RuntimeError("worker died inside proposal file effects")
        return result
    def record(ws_id, event, payload=None, **kwargs):
        if phase == "receipt" and event == "spec_proposed" and not fired:
            fired.append(True)
            raise RuntimeError("worker died before proposal receipt")
        return real_record(ws_id, event, payload, **kwargs)
    with monkeypatch.context() as fault:
        fault.setattr(workspace, "_atomic_write", atomic)
        fault.setattr(store, "record_event", record)
        with pytest.raises(RuntimeError, match="worker died"):
            destination.execute(action)
    reopened = WorkspaceStore(tmp_path, hub=store.hub)
    reopened._emit = emit
    retry = BrainProposalDestination(BrainBuildDestination(reopened, None, tenant_id="t1", workspace_id=wid))
    retry.execute(action)
    retry.execute(action)
    versions = list((store._find(wid) / ".versions/design/proposed-spec.json").glob("*.md"))
    assert len(versions) == 1, "one operation must snapshot the original content exactly once"
    assert versions[0].read_text(encoding="utf-8") == "old proposal"
    assert len(changed) == 1, "same-key replay must not emit file_changed twice"
    assert len([e for e in reopened._events(wid) if e["type"] == "spec_proposed"]) == 1
    assert json.loads(reopened.read_file(wid, "design/proposed-spec.json"))["system_prompt"] == "new proposal"
    with pytest.raises(WorkspaceError, match="different content"):
        retry.execute(_action(prompt="changed", wid=wid))


def test_proposal_pending_intent_blocks_other_keys_and_public_forgery(tmp_path, monkeypatch):
    from brain.ext import workspace
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    destination = BrainProposalDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))
    real_atomic = workspace._atomic_write
    def interrupted(path, text):
        real_atomic(path, text)
        if path.name == "proposed-spec.json":
            raise RuntimeError("worker died")
    with monkeypatch.context() as fault:
        fault.setattr(workspace, "_atomic_write", interrupted)
        with pytest.raises(RuntimeError, match="worker died"):
            destination.execute(_action(wid=wid))
    with pytest.raises(WorkspaceError, match="pending recovery"):
        destination.execute(_action(key="other", wid=wid))
    with pytest.raises(WorkspaceError, match="pending recovery"):
        store.write_file(wid, "design/proposed-spec.json", "overwrite", authority="brain")
    with pytest.raises(WorkspaceError, match="owned"):
        store.write_file(wid, ".proposal-write.json", "{}", authority="brain")
    destination.execute(_action(wid=wid))
    destination.execute(_action(key="other", prompt="later proposal", wid=wid))
    destination.execute(_action(wid=wid))
    assert json.loads(store.read_file(wid, "design/proposed-spec.json"))["system_prompt"] == "later proposal"
    assert len([e for e in store._events(wid) if e["type"] == "spec_proposed"]) == 2


def test_proposal_replay_concurrent_stores_and_workspace_scoped_key(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    store = WorkspaceStore(tmp_path)
    first, second = store.create("t1"), store.create("t1")
    def execute(wid):
        reopened = WorkspaceStore(tmp_path)
        destination = BrainProposalDestination(BrainBuildDestination(reopened, None, tenant_id="t1", workspace_id=wid))
        return destination.execute(_action(wid=wid)).model_result
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(execute, [first, first]))
    assert results[0] == results[1]
    execute(second)  # identical operation key in another workspace is independent
    for wid in (first, second):
        assert len([e for e in store._events(wid) if e["type"] == "spec_proposed"]) == 1


@pytest.mark.parametrize("damage", ["schema", "oversize", "binding", "intervening", "facts"])
def test_proposal_corrupt_intent_or_binding_never_resumes_a_file_write(tmp_path, monkeypatch, damage):
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    destination = BrainProposalDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))
    with monkeypatch.context() as fault:
        fault.setattr(store, "record_event", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("worker died")))
        with pytest.raises(RuntimeError, match="worker died"):
            destination.execute(_action(wid=wid))
    journal = store._find(wid) / ".proposal-write.json"
    before = store.read_file(wid, "design/proposed-spec.json")
    action = _action(wid=wid)
    if damage == "schema":
        journal.write_text('{"schema": 1}', encoding="utf-8")
    elif damage == "oversize":
        with journal.open("wb") as stream:
            stream.truncate(12 * 2 * 1024 * 1024 + 1024 * 1024 + 1)
    elif damage == "binding":
        action.prepared.resource_key = "brain:workspace:ws_000000000000:proposal"
    elif damage == "intervening":
        (store._find(wid) / "design/proposed-spec.json").write_text("unrelated write", encoding="utf-8")
        before = "unrelated write"
    else:
        value = json.loads(journal.read_text(encoding="utf-8"))
        value["facts"]["provisional"] = not value["facts"]["provisional"]
        shown = json.loads(value["result"])
        shown["provisional"] = value["facts"]["provisional"]
        value["result"] = json.dumps(shown)
        journal.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(WorkspaceError):
        destination.recover(action)
    assert store.read_file(wid, "design/proposed-spec.json") == before and store._events(wid) == []


def test_proposal_private_fixed_path_refuses_a_contained_directory_alias(tmp_path):
    import os
    import subprocess
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    root = store._find(wid)
    (root / "design").rename(root / "narrative-design")
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "design"), str(root / "narrative-design")],
                       check=True, capture_output=True)
    else:
        (root / "design").symlink_to(root / "narrative-design", target_is_directory=True)
    destination = BrainProposalDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))
    with pytest.raises(WorkspaceError, match="alias"):
        destination.execute(_action(wid=wid))
    assert not (root / "narrative-design/proposed-spec.json").exists() and store._events(wid) == []


def test_proposal_completed_receipt_corruption_fails_closed(tmp_path):
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    destination = BrainProposalDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))
    destination.execute(_action(wid=wid))
    [event] = store._events(wid)
    event["payload"]["model_result"] = json.dumps({"workspace_id": wid, "spec_hash": "sha256:wrong"})
    (store._find(wid) / "events.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
    before = store.read_file(wid, "design/proposed-spec.json")
    with pytest.raises(WorkspaceError, match="receipt"):
        destination.recover(_action(wid=wid))
    assert store.read_file(wid, "design/proposed-spec.json") == before
