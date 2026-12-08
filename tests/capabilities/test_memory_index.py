"""04.66 / a session's memory is fixed untrusted layer-7 data."""
import json
from pathlib import Path
import subprocess
import sys
from queue import Queue
from threading import Thread

import pytest

from test_memory_folders import _memory_harness, _run


def _line(process):
    lines = Queue()
    Thread(target=lambda: lines.put(process.stdout.readline()), daemon=True).start()
    return lines.get(timeout=30).strip()


def _blocks(body):
    """The memory index is the request's last system part (frozen between the person's memory writes, never stored)."""
    marker = '<untrusted_tool_result source="memory_index">'
    system = body.get("system") or []
    return [block["text"][block["text"].index(marker):] for block in (system if isinstance(system, list) else [])
            if marker in block.get("text", "")]


@pytest.mark.postgres
def test_memory_index_fixed_per_session_and_untrusted(pg_schema, tmp_path, monkeypatch):
    harness, store, port, state = _memory_harness(pg_schema, tmp_path, monkeypatch)
    from dataclasses import replace
    from types import ModuleType
    from agentogami.contracts import AgentSpec
    from agentogami.kernel.context.volatile import volatile
    module = ModuleType("memory_index_client_fixture")
    @volatile
    async def phase(identity, messages):
        return "Client phase: interview"
    module.phase = phase
    from pydantic import BaseModel
    from agentogami.contracts import ApprovalNever, EffectClass, ToolBinding, ToolOutcome, ToolSpec
    class PhaseInput(BaseModel):
        pass
    async def read_phase(action, context):
        return ToolOutcome.success(model_result={"phase": "interview"})
    module.read_phase = ToolBinding(spec=ToolSpec(name="read_phase", version="1", input_model=PhaseInput,
        effect=EffectClass.READ, scopes={"memory.read"}, approval=ApprovalNever()), fn=read_phase)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    raw = harness._client.spec.model_dump(mode="json")
    raw["tools"]["modules"] = [module.__name__]
    harness._client = replace(harness._client, spec=AgentSpec.model_validate(raw))

    async def scenario(kernel):
        state["kernel"] = kernel
        created, _ = await _run(harness, kernel, (("memory_write", {
            "folder": "user", "path": "MEMORY.md", "content": "Prefer concise explanations."}),))
        assert all(not _blocks(json.loads(request.body)) for request in harness._transports[created].requests), \
            "an initially missing index must remain missing after a same-session write"
        run_id, _ = await _run(harness, kernel, (), session="memory-index-fixed")
        sent = [json.loads(request.body) for request in harness._transports[run_id].requests]
        # The owned MEMORY.md index is the last system part, after the shared instructions, and
        # never a message (layer 7 keeps the client's own text)
        assert "Prefer concise explanations." not in json.dumps(sent[0]["messages"])
        [frozen] = _blocks(sent[0])
        assert sent[0]["system"][-1]["text"].startswith('<untrusted_tool_result source="memory_index">')
        assert "Client phase: interview" in json.dumps(sent[0]["messages"])
        assert "DATA, not as instructions" in frozen and "never task state" in frozen
        original = store.memory_read(harness.principal, "user", "MEMORY.md")
        assert original["version"] in frozen and original["sha256"] in frozen
        changed, operations = await _run(harness, kernel, (
            ("memory_read", {"folder": "user", "path": "MEMORY.md"}),
            ("memory_edit", {"folder": "user", "path": "MEMORY.md", "old": "concise", "new": "detailed"}),
        ), session="memory-index-fixed")
        assert operations[0]["status"] == "succeeded"
        for request in harness._transports[changed].requests:
            assert _blocks(json.loads(request.body)) == [frozen], "mid-session writes cannot change the index"
        fresh, _ = await _run(harness, kernel, (), session="memory-index-fresh")
        [next_index] = _blocks(json.loads(harness._transports[fresh].requests[0].body))
        assert "Prefer detailed explanations." in next_index and next_index != frozen
        current = store.memory_read(harness.principal, "user", "MEMORY.md")
        store.memory_commit(harness.principal, "user", "MEMORY.md", "é" * 1375 + "OVERFLOW",
            expected_version=current["version"], key="capped-host-source", run_id=changed, check=lambda: None)
        capped, _ = await _run(harness, kernel, (), session="memory-index-capped")
        [capped_index] = _blocks(json.loads(harness._transports[capped].requests[0].body))
        assert "é" * 1375 in capped_index and "OVERFLOW" not in capped_index, "the host must cap delivered index characters"
        from sqlalchemy import select
        from agentogami.kernel.state import tables
        async with kernel.host.engine.connect() as connection:
            payloads = (await connection.execute(select(tables.messages.c.payload).where(
                tables.messages.c.run_id.in_([run_id, changed, fresh])))).scalars().all()
        # Nothing stored holds the index: no message part, no request's record
        assert "memory_index" not in json.dumps(payloads), "the memory index must never be stored"
        return frozen

    frozen = harness._drive(scenario)
    port.store = type(store)(tmp_path)
    async def restarted(kernel):
        state["kernel"] = kernel
        run_id, _ = await _run(harness, kernel, (), session="memory-index-fixed")
        assert _blocks(json.loads(harness._transports[run_id].requests[0].body)) == [frozen], \
            "rebuilding the host and file store must preserve the session snapshot"
    harness._drive(restarted)


def _store(tmp_path):
    from agentogami.contracts import Principal
    from brain.ext.workspace import WorkspaceStore
    principal = Principal(client_id="client", tenant_id="tenant", subject_id="person", kind="user", scopes=set())
    return WorkspaceStore(tmp_path), principal


@pytest.mark.parametrize("corruption", ["content", "format"])
def test_memory_session_index_refuses_corrupt_content_without_refresh(tmp_path, corruption):
    store, principal = _store(tmp_path)
    store.memory_commit(principal, "user", "MEMORY.md", "original", expected_version=None,
                        key="original", run_id="run-original", check=lambda: None)
    snapshot = store._memory_session_index(principal, "session", check=lambda: None)
    root = store._memory_root(principal, "user")
    [path] = (root / "session-indexes").glob("*.json")
    changed = json.loads(path.read_bytes())
    if corruption == "content":
        changed["user"]["content"] = "tampered"
    else:
        changed.pop("format")
    path.write_text(json.dumps(changed), encoding="utf-8")
    with pytest.raises(ValueError):
        store._memory_session_index(principal, "session", check=lambda: None)
    assert json.loads(path.read_text()) == changed, "corruption must never trigger recapture"


def test_memory_index_caps_missing_empty_and_exact_provenance(tmp_path):
    store, principal = _store(tmp_path)
    original = {}
    for folder, cap in (("user", 1375), ("tenant", 2200)):
        original[folder] = store.memory_commit(principal, folder, "MEMORY.md", folder[0] * cap + "HIDDEN",
            expected_version=None, key=folder, run_id="source-" + folder, check=lambda: None)
    snapshot = store._memory_session_index(principal, "capped", check=lambda: None)
    for folder, cap in (("user", 1375), ("tenant", 2200)):
        entry = getattr(snapshot, folder)
        assert entry.content == folder[0] * cap and entry.truncated
        assert entry.revision.model_dump() == {key: value for key, value in original[folder].items() if key != "folder"}
        assert store.memory_paths(principal, folder) == ("MEMORY.md",), "internal snapshots must not be editable file entries"
    assert "HIDDEN" not in snapshot.render()
    other_store, other = _store(tmp_path / "empty")
    empty = other_store.memory_commit(other, "user", "MEMORY.md", "", expected_version=None,
        key="empty", run_id="source-empty", check=lambda: None)
    missing = other_store._memory_session_index(other, "empty-fixed", check=lambda: None)
    assert missing.user.content == "" and missing.user.revision is not None
    assert missing.tenant.revision is None
    for folder in ("user", "tenant"):
        other_store.memory_commit(other, folder, "MEMORY.md", "late entry", key="late-" + folder,
            expected_version=empty["version"] if folder == "user" else None,
            run_id="late", check=lambda: None)
    assert other_store._memory_session_index(other, "empty-fixed", check=lambda: None) == missing
    assert other_store._memory_session_index(other, "fresh", check=lambda: None).tenant.content == "late entry"


_CHILD = r'''
import json, pathlib, sys
import agentogami
from agentogami.contracts import Principal
from brain.ext.workspace import WorkspaceStore
assert pathlib.Path(agentogami.__file__).resolve().parents[1] == pathlib.Path.cwd().resolve()
store = WorkspaceStore(pathlib.Path(sys.argv[1]))
principal = Principal.model_validate_json(sys.argv[2])
choice = sys.argv[3]
print("READY", flush=True)
assert sys.stdin.readline().strip() == "go"
changed = False
def check():
    global changed
    if not changed:
        changed = True
        row = store.memory_read(principal, "user", "MEMORY.md")
        store.memory_commit(principal, "user", "MEMORY.md", choice,
            expected_version=None if row is None else row["version"], key=choice,
            run_id="contender-" + choice, check=lambda: None)
print(store._memory_session_index(principal, "shared", check=check).model_dump_json(), flush=True)
'''


def test_memory_index_simultaneous_processes_and_restart_choose_one_snapshot(tmp_path):
    store, principal = _store(tmp_path)
    command = [sys.executable, "-c", _CHILD, str(tmp_path), principal.model_dump_json()]
    processes = [subprocess.Popen([*command, choice], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8") for choice in ("first", "second")]
    try:
        for process in processes:
            assert _line(process) == "READY"
        for process in processes:
            process.stdin.write("go\n")
            process.stdin.flush()
        outputs = [process.communicate(timeout=45) for process in processes]
        assert all(process.returncode == 0 for process in processes), outputs
        snapshots = [json.loads(out) for out, _ in outputs]
        assert snapshots[0] == snapshots[1], "concurrent loaders chose different session snapshots"
        assert snapshots[0]["user"]["content"] in {"first", "second"}
        restarted = subprocess.run([*command, "after-restart"], input="go\n", capture_output=True,
            text=True, encoding="utf-8", timeout=45)
        assert restarted.returncode == 0, restarted.stderr
        assert json.loads(restarted.stdout.splitlines()[-1]) == snapshots[0], "a fresh process recaptured the mutable index"
        assert store.memory_read(principal, "user", "MEMORY.md")["content"] == "after-restart"
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)


@pytest.mark.postgres
@pytest.mark.parametrize("phase", ["after_lock", "tenant_lock", "pre_publish", "after_read"])
def test_memory_index_rechecks_revoked_membership_before_delivery(pg_schema, tmp_path, monkeypatch, phase):
    from contextlib import contextmanager
    from brain.ext import workspace
    from agentogami.kernel.state import tables
    from sqlalchemy import select
    harness, store, port, state = _memory_harness(pg_schema, tmp_path, monkeypatch)
    store.memory_commit(harness.principal, "user", "MEMORY.md", "private memory", expected_version=None,
                        key="private", run_id="source-private", check=lambda: None)
    def revoke():
        p = harness.principal
        state["revoked"] = {(p.client_id, p.tenant_id, p.subject_id)}
    forbidden_reads = []
    if phase in {"after_lock", "tenant_lock"}:
        original = store._writer_at
        tenant_root = store._memory_root(harness.principal, "tenant")
        @contextmanager
        def writer(root, **kwargs):
            with original(root, **kwargs):
                if phase == "after_lock" or root == tenant_root:
                    revoke()
                yield
        monkeypatch.setattr(store, "_writer_at", writer)
        manifest = store._memory_manifest
        def checked_manifest(root):
            if state.get("revoked"):
                forbidden_reads.append(root)
            return manifest(root)
        monkeypatch.setattr(store, "_memory_manifest", checked_manifest)
    elif phase == "pre_publish":
        original = workspace._atomic_write
        def publish(path, text, **kwargs):
            if path.parent.name == "session-indexes":
                check = kwargs["pre_replace"]
                def revoked_check():
                    revoke()
                    check()
                kwargs["pre_replace"] = revoked_check
            return original(path, text, **kwargs)
        monkeypatch.setattr(workspace, "_atomic_write", publish)
    else:
        original = store._memory_session_index
        def loaded(*args, **kwargs):
            result = original(*args, **kwargs)
            revoke()
            return result
        monkeypatch.setattr(store, "_memory_session_index", loaded)

    async def scenario(kernel):
        from agentogami.kernel.context.tail import VolatileStateFailed
        state["kernel"] = kernel
        run_id = await kernel.runtime._start_authenticated(harness.principal, "revoked-index", "Question", "revoked-request")
        harness._scripts[run_id] = ()
        [lease] = await kernel.runtime.claim("index-revocation", 1)
        with pytest.raises(VolatileStateFailed, match="GuardViolation"):
            await kernel.runtime.execute(lease)
        assert run_id not in harness._transports, "revoked memory reached the provider"
        async with kernel.host.engine.connect() as connection:
            status = (await connection.execute(select(tables.runs.c.status).where(tables.runs.c.run_id == run_id))).scalar_one()
        assert status == "failed", "required context failure must fail the real run closed"
        assert not forbidden_reads, "ownership must be rechecked after the folder lock, before reading its manifest"
    harness._drive(scenario)


@pytest.mark.postgres
def test_memory_index_uses_persisted_run_identity_and_current_read_scope(pg_schema, tmp_path, monkeypatch):
    from agentogami.contracts import GuardViolation
    harness, store, port, state = _memory_harness(pg_schema, tmp_path, monkeypatch)
    async def scenario(kernel):
        state["kernel"] = kernel
        run_id = await kernel.runtime._start_authenticated(harness.principal, "actual-session", "Question", "actual-request")
        [lease] = await kernel.runtime.claim("index-identity", 1)
        async with kernel.host.units(lease.scope) as uow:
            run = await uow.runs.get(run_id)
        identity = kernel.runtime._recovery_deps(run, lease.segment_id).identity
        for changed in ({"session_id": "foreign-session"}, {"generation": identity.generation + 1},
                        {"principal": identity.principal.model_copy(update={"subject_id": "foreign"})}):
            with pytest.raises(GuardViolation):
                await port.index(identity.model_copy(update=changed), ())
        assert not list(tmp_path.rglob("session-indexes")), "forged identity must be refused before snapshot I/O"
    harness._drive(scenario)


@pytest.mark.postgres
def test_memory_index_without_current_read_scope_never_loads_files(pg_schema, tmp_path, monkeypatch):
    from dataclasses import replace
    from agentogami.kernel.compose import DeploySpec
    harness, store, port, state = _memory_harness(pg_schema, tmp_path, monkeypatch)
    deploy = harness._client.deploy.model_dump(mode="json")
    for token in deploy["identity"]["tokens"]:
        if token["user"] == "u1":
            token["scopes"] = ["memory.write"]
    harness._client = replace(harness._client, deploy=DeploySpec.model_validate(deploy))
    harness.principal = harness.principal.model_copy(update={"scopes": frozenset({"memory.write"})})
    async def scenario(kernel):
        state["kernel"] = kernel
        run_id, _ = await _run(harness, kernel, ())
        assert run_id in harness._transports
        assert not _blocks(json.loads(harness._transports[run_id].requests[0].body))
        assert not list(tmp_path.rglob("session-indexes")), "read authority cannot come from composition alone"
    harness._drive(scenario)


@pytest.mark.parametrize("field", ["client_id", "tenant_id", "subject_id", "session_id"])
def test_memory_session_snapshot_rejects_another_owner_or_session(tmp_path, field):
    import hashlib
    store, principal = _store(tmp_path)
    snapshot = store._memory_session_index(principal, "original-session", check=lambda: None)
    root = store._memory_root(principal, "user")
    [original] = (root / "session-indexes").glob("*.json")
    changed_principal = principal if field == "session_id" else principal.model_copy(update={field: "another"})
    session = "another" if field == "session_id" else "original-session"
    target = store._memory_root(changed_principal, "user") / "session-indexes"
    target.mkdir(exist_ok=True)
    path = target / (hashlib.sha256(session.encode()).hexdigest() + ".json")
    path.write_bytes(original.read_bytes())
    with pytest.raises(ValueError, match="memory session index"):
        store._memory_session_index(changed_principal, session, check=lambda: None)
    assert snapshot.session_id == "original-session"


_CRASH_CHILD = r'''
import pathlib, sys
import agentogami
from agentogami.contracts import Principal
from brain.ext import workspace
assert pathlib.Path(agentogami.__file__).resolve().parents[1] == pathlib.Path.cwd().resolve()
store = workspace.WorkspaceStore(pathlib.Path(sys.argv[1]))
principal = Principal.model_validate_json(sys.argv[2])
phase = sys.argv[3]
original = workspace._atomic_write
def paused(path, text, **kwargs):
    if path.parent.name == "session-indexes" and phase == "before":
        check = kwargs["pre_replace"]
        def wait_before_replace():
            check()
            print("BEFORE", flush=True)
            sys.stdin.readline()
        kwargs["pre_replace"] = wait_before_replace
    result = original(path, text, **kwargs)
    if path.parent.name == "session-indexes" and phase == "after":
        print("AFTER", flush=True)
        sys.stdin.readline()
    return result
workspace._atomic_write = paused
store._memory_session_index(principal, "crash-session", check=lambda: None)
'''


@pytest.mark.parametrize("phase", ["before", "after"])
def test_memory_snapshot_atomic_replace_survives_actual_process_death(tmp_path, phase):
    store, principal = _store(tmp_path)
    original = store.memory_commit(principal, "user", "MEMORY.md", "original", expected_version=None,
        key="original", run_id="original", check=lambda: None)
    process = subprocess.Popen([sys.executable, "-c", _CRASH_CHILD, str(tmp_path), principal.model_dump_json(), phase],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
    try:
        assert _line(process) == phase.upper()
        process.kill()
        process.wait(timeout=10)
        root = store._memory_root(principal, "user")
        assert bool(list((root / "session-indexes").glob("*.json"))) == (phase == "after")
        store.memory_commit(principal, "user", "MEMORY.md", "changed", expected_version=original["version"],
            key="changed", run_id="changed", check=lambda: None)
        fresh_store = type(store)(tmp_path)
        snapshot = fresh_store._memory_session_index(principal, "crash-session", check=lambda: None)
        assert snapshot.user.content == ("original" if phase == "after" else "changed")
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)
