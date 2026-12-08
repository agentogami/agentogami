"""T05.43: generated-client five-step proof, offline (design 12.3).

The pinned release is not installed/published here. Use this lane's actual core,
Postgres, registered callbacks, native destination and authenticated host routes.
"""
import asyncio
import importlib
import json
import os
import subprocess
import sys
from queue import Queue
from threading import Event
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
import yaml

from agentogami.adapters.secrets import EnvSecretResolver
from agentogami.api import LookupFound, LookupIndeterminate, RunStatus
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.cli import main
from agentogami.hosts.client import load_client
from agentogami.hosts.services import host_client_deps
from agentogami.hosts.settings import HostSettings
from agentogami.hosts.test import child_command, child_environ
from agentogami.testing.conformance.composition import assembled, migrate
from agentogami.testing.lost_response import lost_response, registered_fixtures
from agentogami.testing.reference.harness import ReferenceKernel
from agentogami.testing.fixture_harness import fixture_setup
from test_services_seam import host_environ, migrated, start  # noqa: F401  (migrated: a fixture)


@pytest.fixture
def v2_client(tmp_path, monkeypatch):
    root = tmp_path / "receipt-agent"
    assert main(["new", "receipt-agent", "--dir", str(root)]) == 0
    monkeypatch.syspath_prepend(str(root / "src"))
    yield root
    for name in tuple(sys.modules):
        if name == "receipt_agent" or name.startswith("receipt_agent."):
            sys.modules.pop(name)


def _enable_write(root):
    path = root / "agent.yaml"
    spec = yaml.safe_load(path.read_text(encoding="utf-8"))
    spec.update(profile="act", policy={
        "roles": {"requester": ["text.read", "notes.write"], "supervisor": ["notes.write"]},
        "approvals": {"notes.create": {"reviewers": {"role": "supervisor", "not_requester": True}}},
    })
    spec["tools"]["modules"].append("receipt_agent.write_tools")
    path.write_text(yaml.safe_dump(spec), encoding="utf-8")
    for env in ("dev", "prod"):
        path = root / "deploy" / f"{env}.yaml"
        deploy = yaml.safe_load(path.read_text(encoding="utf-8"))
        deploy["identity"] = {"tokens": [
            {"token": {"secret": "requester"}, "account": "t1", "user": "u1",
             "scopes": ["text.read", "notes.write"], "roles": ["requester"]},
            {"token": {"secret": "reviewer"}, "account": "t1", "user": "reviewer-1",
             "roles": ["supervisor"]},
        ]}
        path.write_text(yaml.safe_dump(deploy), encoding="utf-8")


def install_entry(root):
    """What `pip install -e .` leaves of the generated pyproject's `agentogami.services` entries: a dist-info beside `src`,
    which is on `sys.path`, where `importlib.metadata` finds it. The entry itself is read from the generated file."""
    import tomllib

    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    entries = project.get("entry-points", {}).get("agentogami.services")
    assert entries == {"receipt_agent.write_tools": "receipt_agent.services:host_deps"}, (
        "the template declares the write example's deps factory through its own agentogami.services entry (A1-02)")
    info = root / "src" / "receipt_agent-0.1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: receipt-agent\nVersion: 0.1.0\n", encoding="utf-8")
    (info / "entry_points.txt").write_text(
        "[agentogami.services]\n" + "".join(f"{name} = {target}\n" for name, target in entries.items()), encoding="utf-8")


def stock_settings(root, tmp_path):
    return HostSettings(database_url="postgresql+psycopg://nobody:none@127.0.0.1:1/x_test", client_id="c1",
                        artifacts_dir=tmp_path / "blobs", client_root=root, env="prod")


def test_template_write_example_is_bound_by_the_stock_hosts_services_factory(v2_client, tmp_path):
    """A1-02: the generated write client brings its own destination through its own `agentogami.services` entry;
    the stock host (`hosts/__main__.py:_run` -> `host_client_deps`) builds it from the deploy file's identity table, with no
    edit outside the client folder. An assist-only spec lists no write module, so it asks for none."""
    root = v2_client
    _enable_write(root)
    install_entry(root)
    client = load_client(root, "prod")
    destination = asyncio.run(host_client_deps(stock_settings(root, tmp_path), client, EnvSecretResolver({})))
    store_type = importlib.import_module("receipt_agent.note_store").NoteStore
    assert isinstance(destination, store_type) and destination.tenant_id == "t1"
    assert destination.root.parent == tmp_path / "notes", "the notes sit next to the host's artifacts folder"
    assist = load_client(root, "prod")
    object.__setattr__(assist, "spec", assist.spec.model_copy(update={"tools": assist.spec.tools.model_copy(
        update={"modules": ["receipt_agent.tools"]})}))
    assert asyncio.run(host_client_deps(stock_settings(root, tmp_path), assist, EnvSecretResolver({}))) is None


@pytest.mark.postgres
@pytest.mark.slow
def test_template_write_client_starts_on_the_stock_host_with_its_note_destination(tmp_path, migrated):
    """A1-02 on the real process: `python -m agentogami.hosts` starts the generated write client with the entry installed, the
    brain package absent, and its factory has made the note destination (its tenant folder) next to the artifacts folder."""
    import hashlib

    root = tmp_path / "receipt-agent"
    assert main(["new", "receipt-agent", "--dir", str(root)]) == 0
    _enable_write(root)
    install_entry(root)
    extra = {"AGENTOGAMI_SECRET_" + name: "offline-placeholder-" + name for name in ("ANTHROPIC_API_KEY", "REQUESTER", "REVIEWER")}
    code, log, _workspaces = start(host_environ(migrated, tmp_path, root, [root / "src"], brain=False, extra=extra), tmp_path)
    assert code is None, log[-1500:]
    assert (tmp_path / "notes" / hashlib.sha256(b"t1").hexdigest()).is_dir(), log[-1500:]


@pytest.mark.postgres
def test_new_client_five_step_path(v2_client, pg_schema, monkeypatch, capsys):
    root = v2_client
    # Steps 1-3: generated READ default, own spec, opt-in domain write + fixture.
    assert (root / "src/receipt_agent/write_tools.py").is_file(), "template v2 must ship the governed write example"
    monkeypatch.chdir(root)
    monkeypatch.setenv("AGENTOGAMI_SECRET_POSTGRES_DSN", os.environ["AGENTOGAMI_TEST_DATABASE_URL"])
    for name in ("ANTHROPIC_API_KEY", "REQUESTER", "REVIEWER"):
        monkeypatch.setenv("AGENTOGAMI_SECRET_" + name, "offline-placeholder-" + name)
    assert main(["check", "--env", "prod"]) == 0
    path = root / "agent.yaml"
    original = path.read_text(encoding="utf-8")
    raw = yaml.safe_load(original)
    raw["tools"]["modules"].append("receipt_agent.write_tools")
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    assert main(["check", "--env", "prod"]) == 1, "assist must refuse the WRITE example"
    path.write_text(original, encoding="utf-8")
    _enable_write(root)
    assert main(["check", "--env", "prod"]) == 0, capsys.readouterr().out
    client = load_client(root, "prod")
    migrate(pg_schema)
    with assembled(client, pg_schema) as composition:
        [fixture] = registered_fixtures(composition)
        assert fixture.spec.name == "notes.create" and fixture.callback is importlib.import_module(
            "receipt_agent.write_tools").create_note.fn
        # Native unreadability is a real damaged receipt, not a fabricated result.
        proof = lost_response(composition, pg_schema, fixture, unreadable=True)
        assert (proof.status, proof.calls, proof.effects) == ("unknown", ("send", "lookup"), 1)
    # Step 5: the configured offline host, registered reviewer, actual durable
    # write and observable run/approval/event signals; no serve API is invented. The destination is the one the stock
    # host binds: the generated package's own services entry (A1-02), not a hand-built store.
    install_entry(root)
    with fixture_setup(fixture) as inputs:
        destination = asyncio.run(host_client_deps(stock_settings(root, root), client, EnvSecretResolver({})))
        assert type(destination).__name__ == "NoteStore" and destination.root.parent == root / "notes"
        harness = ReferenceKernel(pg_schema, client=client, client_deps=destination)
        harness.principal = inputs.principal.model_copy(update={"client_id": harness.client_id})

        async def host_path(kernel):
            run_id = await harness._admit(kernel, "create the note", (("notes.create", dict(inputs.args)),), None)
            [lease] = await kernel.runtime.claim("template-v2", 1)
            await kernel.runtime.execute(lease)
            paused = await kernel.runtime.result(run_id, harness.principal)
            assert paused.status is RunStatus.WAITING_APPROVAL
            assert list(destination.root.iterdir()) == []
            app = create_app(kernel, await authenticator_for(kernel))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
                assert (await api.get("/api/approvals")).status_code == 401
                headers = {"Authorization": "Bearer conformance-placeholder-reviewer"}
                response = await api.get("/api/approvals?status=pending", headers=headers)
                assert response.status_code == 200, response.text
                [approval] = response.json()
                response = await api.post(f"/api/approvals/{approval['approval_id']}", headers=headers,
                                          json={"decision": "approve", "revision": approval["revision"]})
                assert response.status_code == 200, response.text
            [lease] = await kernel.runtime.claim("template-v2", 1)
            await kernel.runtime.execute(lease)
            result = await kernel.runtime.result(run_id, harness.principal)
            assert result.status is RunStatus.COMPLETED
            [note] = destination.root.iterdir()
            receipt = json.loads(note.read_text(encoding="utf-8"))
            assert receipt["note_id"] == "n-1" and receipt["text"] == "authorized note"
            assert isinstance(destination.lookup(receipt["key"]), LookupFound)
            from sqlalchemy import select
            from agentogami.kernel.state import tables
            async with kernel.host.engine.connect() as conn:
                signals = (await conn.execute(select(tables.outbox_events.c.type).where(
                    tables.outbox_events.c.run_id == run_id))).scalars().all()
            assert {"run.completed", "approval.decided", "operation.attempt"} <= set(signals)
        harness._drive(host_path)
    # Step 4: the exact CLI child selection runs the generated evals AND shared
    # conformance, without downloading/installing or making a model/network call.
    # Run this last so a host-setup error cannot needlessly repeat conformance.
    command = child_command(root, "prod")
    command[1:1] = ["-B"]
    command.extend(["-p", "no:cacheprovider"])
    environ = child_environ(root, os.environ)
    environ["PYTHONPATH"] += os.pathsep + str(Path(__file__).resolve().parents[2])
    done = subprocess.run(command, cwd=root, env=environ, capture_output=True, text=True, timeout=180)
    print("GENERATED CLIENT EVALS AND CONFORMANCE\n" + done.stdout + done.stderr)
    assert done.returncode == 0, done.stdout + done.stderr
    cards = json.loads((root / "capability-cards.json").read_text(encoding="utf-8"))
    assert "F3-after-cancel" in str(cards)


def test_template_ci_rejects_secret_in_agent_yaml_and_kernel_import(v2_client, monkeypatch, capsys):
    root = v2_client
    capsys.readouterr()
    monkeypatch.chdir(root)
    path = root / "agent.yaml"
    original = path.read_text(encoding="utf-8")
    path.write_text(original + "\napi_key: sk-planted-template-v2-never-real\n", encoding="utf-8")
    assert main(["check", "--env", "prod", "--json"]) == 1
    refused = capsys.readouterr().out
    assert "sk-planted-template-v2-never-real" not in refused
    assert json.loads(refused)["ok"] is False
    path.write_text(original, encoding="utf-8")
    (root / "bad_import.py").write_text("from agentogami.kernel import compose\n", encoding="utf-8")
    assert main(["check", "--env", "prod", "--json"]) == 1
    refused = json.loads(capsys.readouterr().out)
    assert any("agentogami.kernel" in p["why"] for p in refused["client"]["problems"])


def test_template_v2_receipt_is_exclusive_bound_and_corruption_is_indeterminate(v2_client):
    path = v2_client / "src/receipt_agent/note_store.py"
    assert path.is_file(), "template v2 must ship the real receipt destination"
    store_type = importlib.import_module("receipt_agent.note_store").NoteStore
    _enable_write(v2_client)
    client = load_client(v2_client, "prod")
    accounts = [entry.account for entry in client.deploy.identity.tokens]
    with pytest.raises(ValueError, match="matching deployment tenant"):
        store_type(v2_client / "notes", tenant_id="other", accounts=accounts)
    store = store_type(v2_client / "notes", tenant_id="t1", accounts=accounts)
    args = {"note_id": "n-1", "text": "authorized note"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: store.record("../../unsafe-key", args), range(2)))
    assert sum(result.kind == "success" for result in results) >= 1
    assert len(list(store.root.iterdir())) == 1
    assert isinstance(store.lookup("../../unsafe-key"), LookupFound)
    original = next(store.root.iterdir()).read_bytes()
    assert json.loads(original) == {"key": "../../unsafe-key", **args}
    other = store_type(v2_client / "notes", tenant_id="other", accounts=["other"])
    assert other.root != store.root and isinstance(other.lookup("../../unsafe-key"), LookupIndeterminate)
    with pytest.raises(ValueError):
        store.record("k2", {**args, "tenant_id": "other"})
    with pytest.raises(ValueError):
        store.record("k2", {**args, "note_id": "../outside"})
    with pytest.raises(ValueError):
        store.record(" ", args)
    assert store.record("../../unsafe-key", {**args, "text": "changed"}).kind != "success"
    assert next(store.root.iterdir()).read_bytes() == original
    next(store.root.iterdir()).write_bytes(b"{")
    assert isinstance(store.lookup("../../unsafe-key"), LookupIndeterminate)


@pytest.mark.parametrize("readback", ["record", "lookup"])
@pytest.mark.parametrize("flush", ["blocked", "error"])
def test_template_v2_existing_note_never_precedes_same_file_durability(v2_client, monkeypatch, readback, flush):
    module = importlib.import_module("receipt_agent.note_store")
    assert Path(module.__file__).resolve() == (v2_client / "src/receipt_agent/note_store.py").resolve()
    store = module.NoteStore(v2_client / "notes", tenant_id="t1", accounts=["t1"])
    args = {"note_id": "n-1", "text": "authorized note"}
    entered, release, durable, observed = Event(), Event(), Event(), Queue()
    real_fsync = os.fsync
    def interrupted_fsync(fd):
        entered.set()
        observed.put("flush")
        if flush == "error":
            raise OSError("injected file fsync failure")
        assert release.wait(10), "test did not release the blocked fsync"
        real_fsync(fd)
        durable.set()
    def contender():
        result = store.record("same-key", args) if readback == "record" else store.lookup("same-key")
        observed.put("result")
        return result
    monkeypatch.setattr(module.os, "fsync", interrupted_fsync)
    if flush == "error":
        try:
            store.record("same-key", args)
        except OSError:
            pass  # the original writer may propagate; read-back still cannot prove it
        assert json.loads(next(store.root.iterdir()).read_text(encoding="utf-8")) == {"key": "same-key", **args}
        result = contender()
        assert not (result.kind == "success" if readback == "record" else isinstance(result, LookupFound)), \
            "readable JSON without any successful file fsync is not a durable receipt"
    else:
        with ThreadPoolExecutor(max_workers=2) as pool:
            original = pool.submit(store.record, "same-key", args)
            try:
                assert entered.wait(10)
                assert observed.get(timeout=10) == "flush"
                pending = pool.submit(contender)
                assert observed.get(timeout=10) == "flush", \
                    "contender returned before independently proving same-file durability"
                assert not durable.is_set() and not pending.done()
            finally:
                release.set()
            assert original.result(timeout=10).kind == "success"
            result = pending.result(timeout=10)
            assert result.kind == "success" if readback == "record" else isinstance(result, LookupFound)
    assert len(list(store.root.iterdir())) == 1


@pytest.mark.parametrize("platform", ["posix", "nt"])
def test_template_v2_directory_sync_is_best_effort_with_explicit_platform_scope(v2_client, monkeypatch, platform):
    module = importlib.import_module("receipt_agent.note_store")
    assert callable(getattr(module, "fsync_directory", None)), "note namespace needs the existing directory-fsync precaution"
    calls = []
    descriptor = object()
    def opened(path, flags):
        calls.append("open")
        return descriptor
    def failed(fd):
        assert fd is descriptor
        calls.append("fsync")
        raise OSError("directory flush unsupported")
    def closed(fd):
        assert fd is descriptor
        calls.append("close")
    monkeypatch.setattr(module, "os", SimpleNamespace(name=platform, O_RDONLY=os.O_RDONLY,
                        open=opened, fsync=failed, close=closed))
    module.fsync_directory(v2_client)
    assert calls == (["open", "fsync", "close"] if platform == "posix" else [])


def test_template_v2_new_namespace_and_receipt_sync_their_directory_entries(v2_client, monkeypatch):
    module = importlib.import_module("receipt_agent.note_store")
    directories, flushed = [], []
    def opened(path, flags):
        directories.append(Path(path))
        return ("directory", Path(path))
    def synced(fd):
        if isinstance(fd, tuple):
            flushed.append(fd[1])
        else:
            os.fsync(fd)  # real canonical file fsync, independent of directory emulation
    monkeypatch.setattr(module, "os", SimpleNamespace(name="posix", O_RDONLY=os.O_RDONLY,
                        open=opened, fsync=synced, close=lambda fd: None))
    root = v2_client / "host-data/notes"
    store = module.NoteStore(root, tenant_id="t1", accounts=["t1"])
    assert directories == [root, root.parent, v2_client], "sync parents of every newly created namespace"
    args = {"note_id": "n-1", "text": "authorized note"}
    assert store.record("one", args).kind == "success"
    assert directories[-1] == store.root and directories == flushed
    before = len(directories)
    assert isinstance(store.lookup("one"), LookupFound)
    assert directories[before:] == [store.root] and directories == flushed


@pytest.mark.postgres
@pytest.mark.parametrize("case", ["normal", "cancel", "corrupt"])
def test_template_v2_flushed_receipt_retains_original_native_f3_callback(v2_client, pg_schema, case):
    _enable_write(v2_client)
    client = load_client(v2_client, "prod")
    migrate(pg_schema)
    with assembled(client, pg_schema) as composition:
        [fixture] = registered_fixtures(composition)
        assert fixture.callback is importlib.import_module("receipt_agent.write_tools").create_note.fn
        proof = lost_response(composition, pg_schema, fixture, cancel=case == "cancel", unreadable=case == "corrupt")
        assert proof.calls == ("send", "lookup") and proof.effects == 1
        assert proof.status == ("unknown" if case == "corrupt" else "succeeded")
