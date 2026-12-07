"""T03.24: real workspace destination, including process boundaries (/076)."""
import json
import time
import inspect
import hashlib
import os
from pathlib import Path

import pytest

from brain.ext.workspace import WorkspaceError, WorkspaceStore
from agentogami.testing.faults import kill_and_reap, kill_at_barrier, spawn_child, wait_for


def test_brain_inventory_recognizes_native_bindings_without_enabling_assist_build(monkeypatch):
    from agentogami.contracts import Profile
    from brain import kernel
    from brain.build import build_agent
    from agentogami.hosts.client import load_client
    from agentogami.kernel.compose import validate

    before = kernel.brain_tool_names()
    assert kernel.build_agent is build_agent
    assert before.count("brain.build_agent") == 1
    with monkeypatch.context() as hidden:
        # Rebinding (not deleting) keeps the module-dict position, so the restored name
        # returns in compose-gathering order even when later tools follow build_agent.
        hidden.setattr(kernel, "build_agent", None)
        assert kernel.brain_tool_names() == [name for name in before if name != "brain.build_agent"]
    assert kernel.build_agent is build_agent
    assert kernel.brain_tool_names() == before

    client = load_client(Path(__file__).resolve().parents[1] / "clients" / "brain", "dev")
    assert client.spec.profile is Profile.OPERATOR  # 05.20: the packaged brain is the operator profile
    assist = client.spec.model_copy(update={"profile": Profile.ASSIST})
    report = validate(assist, client.deploy)
    # Every governed WRITE binding (the working-note, lessons and connection-need tools since
    # 05.17/04.68, plus proposal and build) is refused under assist; the READ tools are not.
    from brain import tool_text
    assert {refusal.where for refusal in report.refusals if refusal.rule == "write-under-assist"} == {
        f"tools.{name}" for name in (*(("try_draft",) if tool_text.PROMPT in tool_text.P12_SURFACE else ()),   # RF-18b: p12's WRITE_RECONCILABLE trial
                                     "propose_spec", "propose_agent_ops", "propose_connector", "propose_domain_tool",
                                      "brain.build_agent", "record_needs",
                                      # RF-22: at p11 update_project replaces design_decision, write_adr and update_briefing
                                      "update_lessons", "update_knowledge_map", "update_project",
                                      "record_connection_need",
                                      # 05.37: the named-query proposal (04.88) and the weekly-check record (04.99)
                                      "propose_named_query", "record_weekly_check")
    }


def test_repeated_build_diff_keeps_first_confirmation_evidence(tmp_path):
    ws = WorkspaceStore(tmp_path)
    wid = ws.create()
    diff = {"schema": 1, "cards": {"added": ["inwindow_memory"], "removed": []},
            "dials": {"changed": []}, "system_prompt_changed": False, "evidence": {"driven_by": "first-confirmation"}}
    ws.write_spec_diff(wid, 1, 2, diff)
    path = ws._find(wid) / "design/spec-diffs/v1-v2.json"
    original = path.read_bytes()
    ws.write_spec_diff(wid, 1, 2, {**diff, "evidence": {"driven_by": "second-confirmation"}})
    assert path.read_bytes() == original, "repeat rewrote immutable diff evidence"


def test_workspace_os_lock_file_is_machine_owned(tmp_path):
    from brain.ext.workspace import AuthorityError
    ws = WorkspaceStore(tmp_path)
    wid = ws.create()
    with pytest.raises(AuthorityError):
        ws.write_file(wid, ".writer.lock", "replace the lock inode", authority="brain")


@pytest.mark.parametrize(("rel", "canonical"), [
    (".writer.lock", ".writer.lock"), ("./.writer.lock", ".writer.lock"),
    ("needs/../.writer.lock", ".writer.lock"), ("needs\\..\\.writer.lock", ".writer.lock"),
    ("./status.json", "status.json"), ("needs/../confirmations.json", "confirmations.json"),
    ("design/../events.jsonl", "events.jsonl"),
])
def test_build_machine_paths_refuse_aliases_without_replacing_source(tmp_path, rel, canonical):
    from brain.ext.workspace import AuthorityError
    ws = WorkspaceStore(tmp_path)
    wid = ws.create()
    with ws.writer(wid):
        pass
    # Inspect the known fixture target without sending the attack through setup.
    target = ws._find(wid) / canonical
    before = (target.read_bytes(), target.stat().st_ino) if target.exists() else None
    path_refused = os.name == "nt" and rel != canonical
    with ws.writer(wid):
        # Windows rejects dot/dotdot before ownership can be selected safely.
        with pytest.raises(WorkspaceError if path_refused else AuthorityError,
                           match="Windows trailing-dot aliases" if path_refused else "owned"):
            ws.write_file(wid, rel, "replace machine truth", authority="brain")
        assert (target.stat().st_ino if target.exists() else None) == (before[1] if before else None)
    assert ((target.read_bytes(), target.stat().st_ino) if target.exists() else None) == before
    events, _ = ws.hub.read(f"ws:{wid}", 0, timeout=0)
    if not path_refused:
        assert any(event["event"] == "authority_violation" for event in events)
    assert not any(event["event"] == "file_changed" for event in events)


@pytest.mark.skipif(os.name != "nt", reason="Windows case-insensitive filesystem spelling")
def test_build_windows_machine_path_case_alias_is_refused(tmp_path):
    from brain.ext.workspace import AuthorityError
    ws = WorkspaceStore(tmp_path)
    wid = ws.create()
    with pytest.raises(AuthorityError):
        ws.write_file(wid, ".WRITER.LOCK", "replace lock", authority="brain")


@pytest.mark.parametrize(("rel", "canonical"), [
    ("resources/../.writer.lock", ".writer.lock"),
    ("resources/../status.json", "status.json"),
    ("resources/../confirmations.json", "confirmations.json"),
    ("resources/../needs/user-needs.md", "needs/user-needs.md"),
])
def test_build_resource_write_cannot_alias_another_authority(tmp_path, rel, canonical):
    ws = WorkspaceStore(tmp_path)
    wid = ws.create()
    with ws.writer(wid):
        pass
    target = ws._find(wid) / canonical
    before = (target.read_bytes(), target.stat().st_ino) if target.exists() else None
    with ws.writer(wid):
        with pytest.raises(WorkspaceError, match=("Windows trailing-dot aliases"
                                                 if os.name == "nt" else "resources/ only")):
            ws.write_resource(wid, rel, "replace another authority")
        assert (target.stat().st_ino if target.exists() else None) == (before[1] if before else None)
    assert ((target.read_bytes(), target.stat().st_ino) if target.exists() else None) == before


@pytest.mark.skipif(os.name != "posix", reason="POSIX flock inode replacement regression")
def test_build_posix_lock_alias_preserves_held_inode_and_process_exclusion(tmp_path):
    from brain.ext.workspace import AuthorityError
    ws = WorkspaceStore(tmp_path / "workspaces")
    wid = ws.create()
    ready = tmp_path / "locked"
    child = spawn_child('''
import os
from brain.ext.workspace import WorkspaceStore
from agentogami.testing.faults import park
ws = WorkspaceStore(os.environ["ROOT"])
with ws.writer(os.environ["WID"]):
    park(os.environ["READY"])
''', env={"ROOT": str(ws.root), "WID": wid, "READY": str(ready)})
    try:
        wait_for(ready.exists, child=child, what="original writer owns lock inode")
        target = ws._find(wid) / ".writer.lock"
        inode = target.stat().st_ino
        for rel in ("./.writer.lock", "needs/../.writer.lock"):
            with pytest.raises(AuthorityError):
                ws.write_file(wid, rel, "replace held lock", authority="brain")
        assert target.stat().st_ino == inode
        with pytest.raises(WorkspaceError, match="retryable"):
            with ws.writer(wid, timeout_s=0.1):
                pytest.fail("second process acquired replacement lock")
    finally:
        kill_and_reap(child)


@pytest.mark.parametrize("change", ["current", "proposal", "tenant"])
def test_build_review_description_uses_captured_version_and_approved_hash(tmp_path, change):
    from types import SimpleNamespace
    from brain.build import BuildArgs, build_agent
    from brain.hosted_spec import _compile_workspace_proposal
    assert getattr(build_agent.spec, "describe_context", None) is not None, "review has no bound diff"
    ws, host, destination, action = build_case(tmp_path)
    wid = destination.workspace_id
    assert destination.execute(action).kind.value == "success"
    expected = destination.preconditions(wid)
    text = json.dumps({"v": 1, "toggles": {"inwindow_memory": True}})
    args = BuildArgs(workspace_id=wid, spec_hash="sha256:" + hashlib.sha256(text.encode()).hexdigest())
    ws.write_file(wid, "design/proposed-spec.json", text, authority="brain")
    if change == "current":
        _, resolved = _compile_workspace_proposal(ws, wid, text, hosted=True)
        version = ws.write_spec_version(wid, resolved)
        ws.set_current(wid, version, reason="build")
    elif change == "proposal":
        ws.write_file(wid, "design/proposed-spec.json", "{}", authority="brain")
    else:
        args = args.model_copy(update={"workspace_id": ws.create("other")})
    if change == "current":
        description = build_agent.spec.describe_context(args, expected, SimpleNamespace(deps=destination))
        assert '"added": ["inwindow_memory"]' in description
        assert '"expected_spec_version": 1' in description
    else:
        with pytest.raises(WorkspaceError):
            build_agent.spec.describe_context(args, expected, SimpleNamespace(deps=destination))


def build_case(root, wid=None, action_json=None):
    from agentogami import contracts as c
    from brain.build import BrainBuildDestination
    from agentogami.testing.brain_build import _BindOnlyHost
    ws = WorkspaceStore(root)
    if wid is None:
        wid = ws.create("tenant")
        text = json.dumps({"v": 1, "toggles": {}})
        ws.write_file(wid, "design/proposed-spec.json", text, authority="brain")
    host = _BindOnlyHost()
    destination = BrainBuildDestination(ws, host, tenant_id="tenant", workspace_id=wid)
    if action_json is None:
        digest = "sha256:" + hashlib.sha256(ws.read_file(wid, "design/proposed-spec.json").encode()).hexdigest()
        prepared = c.PreparedAction(op_id="op", call_key=("run", "call"), tool="brain.build_agent",
            tool_version="1", effect=c.EffectClass.WRITE_RECONCILABLE,
            args={"workspace_id": wid, "spec_hash": digest}, resource_key=f"brain:workspace:{wid}",
            preconditions=destination.preconditions(wid), description="build", digest="a" * 64)
        action = c.AuthorizedAction(prepared=prepared, approval_id="approval", reservation_id=None,
                                    idempotency_key="op", generation=1)
    else:
        action = c.AuthorizedAction.model_validate_json(action_json)
    return ws, host, destination, action


def test_build_over_legacy_unstamped_version_reuses_prebinding_version_and_receipt(tmp_path, monkeypatch):
    from brain.hosted_spec import _compile_workspace_proposal
    ws, host, destination, action = build_case(tmp_path)
    wid = destination.workspace_id
    _, legacy = _compile_workspace_proposal(ws, wid, json.dumps({"v": 1, "toggles": {},
                                                              "system_prompt": "legacy"}), hosted=True)
    # A genuine pre-research-bridge layout: immutable v1, no sibling stamp.
    legacy_path = ws._find(wid) / "design/spec/v1.json"
    legacy_path.write_text(json.dumps(legacy), encoding="utf-8")
    legacy_bytes = legacy_path.read_bytes()
    ws.set_current(wid, 1, reason="build")
    action = action.model_copy(update={"prepared": action.prepared.model_copy(update={
        "preconditions": destination.preconditions(wid)})})

    def lose_before_binding(*args, **kwargs):
        raise RuntimeError("crash gap before binding")

    monkeypatch.setattr(ws, "commit_agent_binding", lose_before_binding)
    assert destination.execute(action).kind.value == "uncertain"
    version_path = ws._find(wid) / "design/spec/v2.json"
    assert version_path.is_file(), "legacy provenance blocked native version preparation"
    version_bytes = version_path.read_bytes()
    assert destination.lookup("op").kind == "absent"
    restarted_ws, _, restarted, repeated = build_case(ws.root, wid, action.model_dump_json())
    outcome = restarted.execute(repeated)
    assert outcome.kind.value == "success"
    assert outcome.receipt["version"] == 2
    assert dict(restarted.execute(repeated).receipt) == dict(outcome.receipt)
    assert dict(restarted.lookup("op").receipt) == dict(outcome.receipt)
    status = restarted_ws.status(wid)
    assert status["spec_current"] == 2
    assert status["client_agent_id"] == outcome.receipt["agent_id"]
    assert status["build_keys"] == {"op": dict(outcome.receipt)}
    assert len(list(version_path.parent.glob("v*.json"))) == 2
    assert version_path.read_bytes() == version_bytes
    assert legacy_path.read_bytes() == legacy_bytes
    assert not (ws._find(wid) / "design/spec-provenance/v1.json").exists()
    assert len([e for e in ws._events(wid) if e["type"] == "user_confirmed"]) == 1


@pytest.mark.parametrize("damage", ["invalid-json", "non-object", "directory", "dangling-link"])
def test_build_corrupt_modern_provenance_refuses_without_new_version(tmp_path, damage):
    from brain.hosted_spec import _compile_workspace_proposal
    ws, _, destination, action = build_case(tmp_path)
    wid = destination.workspace_id
    _, resolved = _compile_workspace_proposal(ws, wid, ws.read_file(wid, "design/proposed-spec.json"), hosted=True)
    ws.write_spec_version(wid, resolved)
    stamp = ws._find(wid) / "design/spec-provenance/v1.json"
    if damage == "dangling-link":
        stamp.unlink()
        target = tmp_path / "stamp-target"
        target.mkdir()
        if os.name == "nt":
            # Reuse the privilege-free junction fixture from test_pass4_fixes.
            import _winapi
            _winapi.CreateJunction(str(target), str(stamp))
        else:
            stamp.symlink_to(target, target_is_directory=True)
        target.rmdir()
        stamp.lstat()  # the entry still exists, despite its missing target
        assert not stamp.exists()
    elif damage == "directory":
        stamp.unlink()
        stamp.mkdir()
    else:
        stamp.write_text("{" if damage == "invalid-json" else "null", encoding="utf-8")
    assert destination.execute(action).kind.value == "uncertain"
    assert destination.lookup("op").kind == "absent"
    assert len(list((ws._find(wid) / "design/spec").glob("v*.json"))) == 1
    assert ws.status(wid).get("client_agent_id") is None


@pytest.mark.parametrize("predecessor", [False, True])
def test_two_process_build_resend_then_late_original_binds_once(tmp_path, predecessor):
    """Original is live before binding while another process looks up and resends."""
    ws, host, destination, action = build_case(tmp_path / "workspaces")
    wid = destination.workspace_id
    if predecessor:
        initial = action.model_copy(update={"idempotency_key": "initial", "approval_id": "initial-approval",
                                           "prepared": action.prepared.model_copy(update={"op_id": "initial"})})
        assert destination.execute(initial).kind.value == "success"
        text = json.dumps({"v": 1, "toggles": {}, "system_prompt": "second build"})
        ws.write_file(wid, "design/proposed-spec.json", text, authority="brain")
        action = action.model_copy(update={"prepared": action.prepared.model_copy(update={
            "args": {"workspace_id": wid, "spec_hash": "sha256:" + hashlib.sha256(text.encode()).hexdigest()},
            "preconditions": destination.preconditions(wid)})})
    ready, release, output = (tmp_path / name for name in ("ready", "release", "outcome"))
    child = spawn_child('''
import os, runpy
from pathlib import Path
from agentogami.testing.faults import wait_for
case = runpy.run_path("tests/test_brain_build_destination.py")["build_case"]
ws, host, destination, action = case(os.environ["ROOT"], os.environ["WID"], os.environ["ACTION"])
prior = ws.status(os.environ["WID"]).get("client_agent_id")
if prior is not None:
    host.resident.add(prior)        # the restarted host has the predecessor resident again (what rehydration did)
real = ws.write_spec_version
def paused(*a, **kw):
    version = real(*a, **kw)
    Path(os.environ["READY"]).touch()
    wait_for(Path(os.environ["RELEASE"]).exists, what="resend committed")
    return version
ws.write_spec_version = paused
outcome = destination.execute(action)
assert not host.prepared
if prior is not None:
    assert prior in host.quiesced, "late original reopened superseded runtime"
Path(os.environ["OUTPUT"]).write_text(outcome.model_dump_json())
''', env={"ROOT": str(ws.root), "WID": wid, "ACTION": action.model_dump_json(),
          "READY": str(ready), "RELEASE": str(release), "OUTPUT": str(output)})
    try:
        wait_for(ready.exists, child=child, what="original prepared immutable version")
        assert destination.lookup("op").kind == "absent"
        assert child.poll() is None
        outcome = destination.execute(action)
        assert outcome.kind.value == "success"
        # A concurrent note writer must not overwrite binding/receipt.
        ws.set_dirty(wid, ["design", "build"])
        release.touch()
        wait_for(output.exists, child=child, what="late original receipt")
        out, err = child.communicate(timeout=20)
        assert child.returncode == 0, err.decode()
        original = json.loads(output.read_text())
        assert original["receipt"] == dict(outcome.receipt)
        status = ws.status(wid)
        assert status["build_keys"]["op"] == dict(outcome.receipt)
        assert len(status["build_keys"]) == (2 if predecessor else 1)
        assert status["dirty"]["design"] and status["dirty"]["build"]
        assert len(list((ws._find(wid) / "design/spec").glob("v*.json"))) == (2 if predecessor else 1)
        assert len([e for e in ws._events(wid) if e["type"] == "user_confirmed"]) == (2 if predecessor else 1)
    finally:
        if child.poll() is None:
            kill_and_reap(child)


@pytest.mark.parametrize("point", ["version", "pointer", "binding"])
def test_build_process_kill_reuses_prebinding_steps_and_rehydrates_commit(tmp_path, point):
    ws, host, destination, action = build_case(tmp_path / "workspaces")
    wid = destination.workspace_id
    barrier = tmp_path / "crash"
    child = spawn_child('''
import os, runpy
from agentogami.testing.faults import park
case = runpy.run_path("tests/test_brain_build_destination.py")["build_case"]
ws, host, destination, action = case(os.environ["ROOT"], os.environ["WID"], os.environ["ACTION"])
point = os.environ["POINT"]
if point == "version":
    original = ws.write_spec_version
    def crash(*args, **kw):
        result = original(*args, **kw)
        park(os.environ["BARRIER"])
        return result
    ws.write_spec_version = crash
else:
    original = ws._write_status
    def crash(wid, status):
        if "op" in status.get("build_keys", {}):
            if point == "binding":
                original(wid, status)
            park(os.environ["BARRIER"])
        return original(wid, status)
    ws._write_status = crash
destination.execute(action)
''', env={"ROOT": str(ws.root), "WID": wid, "ACTION": action.model_dump_json(),
          "POINT": point, "BARRIER": str(barrier)})
    kill_at_barrier(child, barrier, what=f"real build {point}")
    assert destination.lookup("op").kind == ("found" if point == "binding" else "absent")
    outcome = destination.execute(action)
    assert outcome.kind.value == "success"
    assert len(list((ws._find(wid) / "design/spec").glob("v*.json"))) == 1
    assert len([e for e in ws._events(wid) if e["type"] == "user_confirmed"]) == 1
    # (The tail that rehydrated the committed agent on a restarted AgentHost is deleted with the legacy server, 05.73: a restart keeps
    # the persisted spec and routes the owned agent, tests/hosts/test_durable_buildspec.py::test_t0518_rebuild_restart_fresh_and_replay_keep_persisted_spec.)


def test_concurrent_note_writer_retains_dirty_flags_and_build_receipt(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    ws, host, destination, action = build_case(tmp_path / "workspaces")
    version_ready, continue_build = Event(), Event()
    real = ws.write_spec_version
    def pause(*args, **kwargs):
        version = real(*args, **kwargs)
        version_ready.set()
        assert continue_build.wait(20)
        return version
    monkeypatch.setattr(ws, "write_spec_version", pause)
    ready, release = tmp_path / "note-ready", tmp_path / "note-release"
    with ThreadPoolExecutor(max_workers=1) as executor:
        build_future = executor.submit(destination.execute, action)
        assert version_ready.wait(20)
        child = spawn_child('''
import os
from pathlib import Path
from brain.ext.workspace import WorkspaceStore
from agentogami.testing.faults import wait_for
ws = WorkspaceStore(os.environ["ROOT"])
real = ws._write_status
def pause(wid, status):
    Path(os.environ["READY"]).touch()
    wait_for(Path(os.environ["RELEASE"]).exists, what="release note writer")
    real(wid, status)
ws._write_status = pause
ws.set_dirty(os.environ["WID"], ["design", "build", "eval"])
''', env={"ROOT": str(ws.root), "WID": destination.workspace_id,
          "READY": str(ready), "RELEASE": str(release)})
        try:
            wait_for(ready.exists, child=child, what="note writer before status replacement")
            continue_build.set()
            release.touch()
            _, error = child.communicate(timeout=20)
            assert child.returncode == 0, error.decode()
            outcome = build_future.result(timeout=20)
            assert outcome.kind.value == "success"
            status = ws.status(destination.workspace_id)
            assert all(status["dirty"][field] for field in ("design", "build", "eval"))
            assert status["build_keys"]["op"] == dict(outcome.receipt)
        finally:
            continue_build.set()
            if child.poll() is None:
                kill_and_reap(child)


def test_native_build_refuses_unbound_or_other_tenant_workspace(tmp_path):
    from types import SimpleNamespace
    from brain.build import BuildArgs, BrainBuildDestination, build_agent
    ws, host, destination, action = build_case(tmp_path)
    args = BuildArgs.model_validate(dict(action.prepared.args))
    with pytest.raises(WorkspaceError, match="not bound"):
        build_agent.spec.resolve_preconditions(args, SimpleNamespace(deps=None))
    with pytest.raises(WorkspaceError, match="unknown workspace"):
        BrainBuildDestination(ws, host, tenant_id="other", workspace_id=destination.workspace_id)
    other = ws.create("other")
    with pytest.raises(WorkspaceError, match="not this session's workspace"):   # P3's refusal text
        build_agent.spec.resolve_preconditions(args.model_copy(update={"workspace_id": other}), SimpleNamespace(deps=destination))
    assert ws.status(other).get("build_keys", {}) == {}


@pytest.mark.parametrize("damage", ["missing", "malformed", "bad_receipt"])
def test_build_lookup_never_fabricates_absence_from_unreadable_status(tmp_path, damage):
    ws, host, destination, action = build_case(tmp_path)
    path = ws._find(destination.workspace_id) / "status.json"
    if damage == "missing":
        path.unlink()
    elif damage == "malformed":
        path.write_text("{")
    else:
        status = ws.status(destination.workspace_id)
        status["build_keys"] = {"op": {"garbage": True}}
        path.write_text(json.dumps(status))
    assert destination.lookup("op").kind == "indeterminate"


@pytest.mark.parametrize("step", ["prepare", "compile_event", "confirmation_status", "confirmation_ledger",
                                  "version", "diff", "pointer", "binding_ack", "activation", "receipt"])
def test_build_real_step_faults_lookup_and_resend(tmp_path, monkeypatch, step):
    from agentogami.contracts import OutcomeKind
    ws, host, destination, action = build_case(tmp_path)
    wid = destination.workspace_id
    if step == "diff":
        assert destination.execute(action).kind is OutcomeKind.SUCCESS
        text = json.dumps({"v": 1, "toggles": {}, "system_prompt": "next version"})
        ws.write_file(wid, "design/proposed-spec.json", text, authority="brain")
        prepared = action.prepared.model_copy(update={"op_id": "second",
            "args": {"workspace_id": wid, "spec_hash": "sha256:" + hashlib.sha256(text.encode()).hexdigest()},
            "preconditions": destination.preconditions(wid)})
        action = action.model_copy(update={"prepared": prepared, "idempotency_key": "second", "approval_id": "approval-second"})
    target, name = {
        "prepare": (host, "prepare"), "compile_event": (ws, "record_event"),
        "confirmation_status": (ws, "_write_status"), "confirmation_ledger": (ws, "_remember"),
        "version": (ws, "write_spec_version"), "diff": (ws, "write_spec_diff"),
        "pointer": (ws, "_write_status"), "binding_ack": (ws, "commit_agent_binding"),
        "activation": (host, "activate"), "receipt": (ws, "remember_result"),
    }[step]
    original = getattr(target, name)
    hit = []
    def fault(*args, **kwargs):
        relevant = True
        if step == "confirmation_status":
            relevant = "spec_confirmed" in args[1].get("gates", {})
        elif step == "pointer":
            relevant = action.idempotency_key in args[1].get("build_keys", {})
        if relevant and not hit:
            hit.append(True)
            if step in ("version", "diff", "binding_ack"):
                original(*args, **kwargs)
            raise OSError("injected real step failure")
        return original(*args, **kwargs)
    monkeypatch.setattr(target, name, fault)
    outcome = destination.execute(action)
    assert hit, "fault was never reached"
    assert outcome.kind is (OutcomeKind.SUCCESS if step in ("activation", "receipt") else OutcomeKind.UNCERTAIN)
    lookup = destination.lookup(action.idempotency_key)
    assert lookup.kind == ("found" if step in ("binding_ack", "activation", "receipt") else "absent")
    monkeypatch.setattr(target, name, original)
    retried = destination.execute(action)
    assert retried.kind is OutcomeKind.SUCCESS
    assert destination.lookup(action.idempotency_key).receipt == retried.receipt
    confirmations = [e for e in ws._events(wid) if e["type"] == "user_confirmed"
                     and e["payload"]["request_id"] == action.approval_id]
    assert len(confirmations) == 1
    versions = list((ws._find(wid) / "design/spec").glob("v*.json"))
    assert len(versions) == (2 if step == "diff" else 1)
    assert not host.prepared


@pytest.mark.parametrize("refusal", ["hash", "compile", "cas", "already_current", "no_human"])
def test_build_known_refusals_have_no_binding_effect(tmp_path, monkeypatch, refusal):
    from agentogami.contracts import OutcomeKind
    ws, host, destination, action = build_case(tmp_path)
    wid = destination.workspace_id
    if refusal == "hash":
        ws.write_file(wid, "design/proposed-spec.json", "{}", authority="brain")
    elif refusal == "compile":
        text = json.dumps({"v": 1, "toggles": {"not_a_card": True}})
        ws.write_file(wid, "design/proposed-spec.json", text, authority="brain")
        action = action.model_copy(update={"prepared": action.prepared.model_copy(update={"args": {
            "workspace_id": wid, "spec_hash": "sha256:" + hashlib.sha256(text.encode()).hexdigest()}})})
    elif refusal == "cas":
        action = action.model_copy(update={"prepared": action.prepared.model_copy(update={
            "preconditions": {"expected_agent_id": "stale", "expected_spec_version": None}})})
        # A stale expected agent can already be busy/superseded locally. The
        # known CAS refusal must not be obscured by touching that runtime.
        def busy(*args, **kwargs):
            raise RuntimeError("superseded")
        monkeypatch.setattr(host, "quiesce_for_supersession", busy)
    elif refusal == "no_human":
        action = action.model_copy(update={"approval_id": None})
    elif refusal == "already_current":
        assert destination.execute(action).kind is OutcomeKind.SUCCESS
        action = action.model_copy(update={"idempotency_key": "another"})
    prior = ws.status(wid)
    outcome = destination.execute(action)
    assert outcome.kind is OutcomeKind.NO_EFFECT_FAILURE
    after = ws.status(wid)
    assert after.get("build_keys") == prior.get("build_keys")
    assert (after.get("spec_current"), after.get("client_agent_id")) == (prior.get("spec_current"), prior.get("client_agent_id"))


def test_build_lost_status_ack_never_reopens_superseded_agent(tmp_path, monkeypatch):
    ws, host, destination, first = build_case(tmp_path)
    wid = destination.workspace_id
    built = destination.execute(first)
    old_id = built.receipt["agent_id"]
    text = json.dumps({"v": 1, "toggles": {}, "system_prompt": "replacement"})
    ws.write_file(wid, "design/proposed-spec.json", text, authority="brain")
    prepared = first.prepared.model_copy(update={"op_id": "second",
        "args": {"workspace_id": wid, "spec_hash": "sha256:" + hashlib.sha256(text.encode()).hexdigest()},
        "preconditions": destination.preconditions(wid)})
    second = first.model_copy(update={"prepared": prepared, "idempotency_key": "second", "approval_id": "second-approval"})
    original = ws._write_status
    def lost_ack(wid, status):
        original(wid, status)
        if "second" in status.get("build_keys", {}):
            raise OSError("status acknowledgement lost")
    monkeypatch.setattr(ws, "_write_status", lost_ack)
    assert destination.execute(second).kind.value == "uncertain"
    assert destination.lookup("second").kind == "found"
    assert old_id in host.quiesced, "lost ack reopened the superseded runtime"
    current = json.loads((ws._find(wid) / "design/spec/current").read_text())
    assert current["version"] == ws.status(wid)["spec_current"] == 2


def test_workspace_writer_is_bounded_cross_process_and_reentrant(tmp_path):
    ws = WorkspaceStore(tmp_path / "workspaces")
    wid = ws.create()
    assert callable(getattr(ws, "writer", None)), "workspace has no cross-process writer"
    ready = tmp_path / "locked"
    child = spawn_child('''
import os
from brain.ext.workspace import WorkspaceStore
from agentogami.testing.faults import park
ws = WorkspaceStore(os.environ["ROOT"])
with ws.writer(os.environ["WID"]):
    park(os.environ["READY"])
''', env={"ROOT": str(ws.root), "WID": wid, "READY": str(ready)})
    try:
        wait_for(ready.exists, child=child, what="workspace OS lock")
        started = time.monotonic()
        with pytest.raises(WorkspaceError, match="retryable"):
            with ws.writer(wid, timeout_s=0.1):
                ws.set_dirty(wid, ["build"])
        assert time.monotonic() - started < 2
        assert not ws.status(wid)["dirty"]["build"]
    finally:
        kill_and_reap(child)
    with pytest.raises(RuntimeError):
        with ws.writer(wid):
            ws.set_dirty(wid, ["build"])
            raise RuntimeError("release on failure")
    with ws.writer(wid):
        ws.set_dirty(wid, ["design"])
    assert ws.status(wid)["dirty"]["build"]
    assert ws.status(wid)["dirty"]["design"]


def test_confirmation_recovers_event_before_ledger_without_duplicate(tmp_path, monkeypatch):
    ws = WorkspaceStore(tmp_path)
    wid = ws.create()
    original = ws._remember
    def fail(*args):
        raise OSError("ledger unavailable")
    monkeypatch.setattr(ws, "_remember", fail)
    args = dict(subject="spec", subject_ref="sha256:approved", decision="confirm", request_id="approval")
    with pytest.raises(OSError):
        ws.record_user_confirmation(wid, **args)
    monkeypatch.setattr(ws, "_remember", original)
    result = ws.record_user_confirmation(wid, **args)
    events = [json.loads(line) for line in (ws._find(wid) / "events.jsonl").read_text().splitlines()]
    assert len(events) == 1, "retry duplicated authenticated confirmation"
    assert result["event_id"] == events[0]["event_id"]
    assert ws.status(wid)["gates"]["spec_confirmed"]["event_id"] == result["event_id"]


def test_build_versions_reuse_raw_proposal_hash_after_restart(tmp_path):
    ws = WorkspaceStore(tmp_path)
    wid = ws.create()
    assert "spec_hash" in inspect.signature(ws.write_spec_version).parameters, "version has no raw proposal identity"
    one = ws.write_spec_version(wid, {"v": 1, "system_prompt": "resolved"}, spec_hash="sha256:raw")
    restarted = WorkspaceStore(tmp_path)
    assert restarted.write_spec_version(wid, {"v": 1, "system_prompt": "resolved"}, spec_hash="sha256:raw") == one
    assert restarted.write_spec_version(wid, {"v": 1, "system_prompt": "resolved"}, spec_hash="sha256:other") != one
    with pytest.raises(WorkspaceError, match="different resolved"):
        restarted.write_spec_version(wid, {"v": 1, "system_prompt": "changed"}, spec_hash="sha256:raw")


def test_build_binding_receipt_is_atomic_and_key_precedes_cas(tmp_path):
    ws = WorkspaceStore(tmp_path)
    wid = ws.create()
    assert callable(getattr(ws, "commit_agent_binding", None)), "destination has no keyed atomic binding"
    args = dict(expected_version=None, expected_agent_id=None, version=1,
                agent_id="agent-one", reason="build", spec_hash="sha256:raw",
                built={"built": True, "agent_id": "agent-one", "spec_version": 1}, key="operation")
    ws.commit_agent_binding(wid, **args)
    first = ws.status(wid)
    ws.commit_agent_binding(wid, **{**args, "agent_id": "late-original"})
    after = ws.status(wid)
    assert after == first
    assert after["build_keys"] == {"operation": {"version": 1, "agent_id": "agent-one", "spec_hash": "sha256:raw"}}


def test_build_connector_commits_desired_state_and_preserves_grant(tmp_path, monkeypatch):
    from agentogami import contracts
    assert "grant_id" in contracts.AuthorizedAction.model_fields, "connector cannot trace consumed session grant"
    assert (Path(__file__).parents[1] / "clients/brain/src/brain/build.py").is_file(), "brain build connector missing"
    from brain.build import BrainBuildDestination
    from agentogami.testing.brain_build import _BindOnlyHost
    ws = WorkspaceStore(tmp_path)
    wid = ws.create("tenant")
    text = json.dumps({"v": 1, "toggles": {}})
    ws.write_file(wid, "design/proposed-spec.json", text, authority="brain")
    digest = "sha256:" + hashlib.sha256(text.encode()).hexdigest()
    host = _BindOnlyHost()
    destination = BrainBuildDestination(ws, host, tenant_id="tenant", workspace_id=wid)
    prepared = contracts.PreparedAction(op_id="operation", call_key=("run", "call"),
        tool="brain.build_agent", tool_version="1", effect=contracts.EffectClass.WRITE_RECONCILABLE,
        args={"workspace_id": wid, "spec_hash": digest}, resource_key=f"brain:workspace:{wid}",
        preconditions=destination.preconditions(wid), description="build", digest="a"*64)
    action = contracts.AuthorizedAction(prepared=prepared, approval_id=None, grant_id="grant",
        reservation_id=None, idempotency_key="operation", generation=1)
    monkeypatch.setattr(host, "activate", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("activation lost")))
    outcome = destination.execute(action)
    assert outcome.kind == contracts.OutcomeKind.SUCCESS
    receipt = dict(outcome.receipt)
    assert ws.status(wid)["build_keys"]["operation"] == receipt
    assert ws.status(wid)["client_agent_id"] == receipt["agent_id"]
    assert destination.lookup("operation").receipt == outcome.receipt
    assert destination.execute(action).receipt == outcome.receipt
    confirmations = [e for e in ws._events(wid) if e["type"] == "user_confirmed"]
    assert len(confirmations) == 1
    assert confirmations[0]["payload"]["request_id"] == "operation"
    assert confirmations[0]["payload"]["grant_id"] == "grant"
    assert not host.prepared
