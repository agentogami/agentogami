"""The served host's allow-list (Docker feature step 2; the module review's finding F1, its cheap form).

A delivered agent runs `python -m agentogami.hosts` without the brain package. The host layer is one flat package that also
holds Studio's backend, so nothing kept a Studio module from creeping into every delivered agent. This test starts the
real served host as the appliance runs it (the brain package poisoned, as in a venv without it; the UI files on the one
port; owner access and the model screen on; a customer agent with the chat channel and the API on), drives the paths a delivered agent serves (the chat page,
a widget session, a run started through the API and claimed by the worker, the model list), then signs in as the owner
reads the console's overview, usage and tools (step 5), and moves the main role on the model screen, which must end the
host with `EXIT_RESTART` (75) for the supervisor (the step 4 review's C1: the real host's exit path), and compares the `agentogami.hosts.*` and `agentogami.testing.*` modules it
loaded with tests/fixtures/served_host_modules.txt. The model's
address is a closed loopback port, so the run fails at its first model call and nothing leaves the machine.

A module outside the list fails the test: adding one is a reviewed change to the list. A listed module the host no
longer loads fails too, so the list stays exact and can only shrink as finding F1 (split the runtime host from Studio)
and F4 (the lost-response fixture types out of the test kit) are done. What it covers is what it drives: a module
imported inside a handler the test does not call (an approval, a credential card, a delegation) is not seen.
"""

from __future__ import annotations

import json
import os
import queue
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest
from wiring_harness import FAKE_KEY, KEY_VARIABLE, copy_client, edit_yaml

from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.db import PgSchema, isolated_schema, run_async

ROOT = Path(__file__).resolve().parents[2]
ALLOWED = ROOT / "tests" / "fixtures" / "served_host_modules.txt"
WATCHED = ("agentogami.hosts", "agentogami.testing")
# Run the host as `python -m agentogami.hosts` does, and write the loaded modules when it exits.
WRAPPER = ("import atexit, json, runpy, sys\n"
           "out = sys.argv.pop(1)\n"
           "atexit.register(lambda: open(out, 'w').write(json.dumps(sorted(sys.modules))))\n"
           "runpy.run_module('agentogami.hosts', run_name='__main__', alter_sys=True)\n")
POISON = 'raise ModuleNotFoundError("No module named \'brain\'", name="brain")  # a venv without the brain package\n'


def allowed() -> list[str]:
    return [line.split("#", 1)[0].strip() for line in ALLOWED.read_text(encoding="utf-8").splitlines()
            if line.split("#", 1)[0].strip()]


def watched(modules: list[str]) -> list[str]:
    return sorted(m for m in modules if any(m == w or m.startswith(w + ".") for w in WATCHED))


@pytest.fixture
def migrated(pg_schema: PgSchema) -> Iterator[PgSchema]:
    with isolated_schema(pg_schema.url) as schema:

        async def migrate() -> None:
            engine = schema.engine()
            try:
                await upgrade(engine, contract=True)
            finally:
                await engine.dispose()

        run_async(migrate())
        yield schema


TOKEN = "served-host-allow-list-token-0123456789"
WIDGET_KEY = "allowlistwidgetkey0001"


def served_client(tmp_path: Path, port: int) -> Path:
    """The example client as a delivered customer agent: the chat channel and the API on, one staff token, and its
    model at a closed loopback port (nothing is sent anywhere)."""
    root = copy_client(tmp_path)
    edit_yaml(root / "agent.yaml", lambda spec: spec.update(audience="customer"))

    def deploy(data: dict) -> None:
        data["channels"] = ["authenticated_api", "public_widget"]
        for provider in data["providers"].values():
            provider["base_url"] = "http://127.0.0.1:9/" + provider["wire"]
        data.setdefault("identity", {})["tokens"] = [{"token": {"secret": "allow-list-token"}, "account": "c1",
                                                      "user": "staff", "scopes": ["text.read"], "roles": []}]

    edit_yaml(root / "deploy" / "dev.yaml", deploy)
    (root / "deploy" / "dev.delivery.yaml").write_text(
        "openai: true\nmcp: true\nwidget:\n"
        f"  public_key: {WIDGET_KEY}\n  allowed_origins: ['http://127.0.0.1:{port}']\n  account: c1\n"
        "  scopes: [text.read]\n  session_secret: {secret: allow-list-session}\n", encoding="utf-8")
    return root


def drive(base: str) -> list[int]:
    """The requests a delivered agent answers, without a model: their status codes, for the failure message."""
    def call(method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
        request = urllib.request.Request(base + path, method=method, headers={"Content-Type": "application/json",
                                         **(headers or {})}, data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(request, timeout=20) as answer:
                raw = answer.read()
                return answer.status, (json.loads(raw) if raw[:1] in (b"{", b"[") else {})
        except urllib.error.HTTPError as error:
            return error.code, {}

    staff = {"Authorization": f"Bearer {TOKEN}"}
    codes = [call("GET", "/chat")[0], call("GET", "/widget.js")[0],
             call("GET", f"/widget/v1/config?public_key={WIDGET_KEY}")[0],
             call("POST", "/widget/v1/session", {"public_key": WIDGET_KEY}, {"Origin": base})[0],
             call("GET", "/v1/models", headers=staff)[0]]
    started, run = call("POST", "/api/sessions/allow-list-1/runs", {"input": "hello", "request_key": "allow-list-1"},
                        staff)
    codes.append(started)
    if started == 202:
        state = None
        for _ in range(240):  # until the worker has claimed it and its model call failed (60 s on a loaded machine)
            status, got = call("GET", f"/api/runs/{run['run_id']}", headers=staff)
            state = got.get("status")
            if state in ("failed", "completed", "cancelled", "limit_reached"):
                break
            time.sleep(0.25)
        codes.append(status)
        assert state in ("failed", "completed", "cancelled", "limit_reached"), f"the run never ended: {state}"
    # phase 2: the MCP server answers `initialize` through the real `serve` loop (its session manager is entered in the loop exit stack)
    codes.append(call("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "allow-list", "version": "1"}}},
        {**staff, "Accept": "application/json, text/event-stream"})[0])
    return codes


def change_model(base: str, setup: str) -> list[int]:
    """The owner's first sign-in, a key for a compatible server at a closed loopback port, and the main role moved to
    it: the status codes. Nothing leaves the machine: the candidate check calls no provider."""
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())

    def call(method: str, path: str, body: dict) -> int:
        request = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", "Origin": base})
        try:
            with opener.open(request, timeout=60) as answer:
                return answer.status
        except urllib.error.HTTPError as error:
            return error.code

    def read(path: str) -> tuple[int, dict]:
        try:
            with opener.open(urllib.request.Request(base + path), timeout=60) as answer:
                return answer.status, json.loads(answer.read())
        except urllib.error.HTTPError as error:
            return error.code, {}

    address = "http://127.0.0.1:9/openai"
    codes = [call("POST", "/api/owner/setup", {"code": setup, "passphrase": "the served host's owner"})]
    # the console's reads (step 5), on the run `drive` started: it is in the owner's account
    overview, usage, tools = (read(f"/api/owner/console/{name}") for name in ("overview", "usage", "tools"))
    assert overview[1].get("runs", {}).get("total", 0) >= 1, overview
    codes.extend([overview[0], usage[0], tools[0]])
    codes.extend([
        call("PUT", "/api/owner/models/keys/compatible", {"key": "sk-served-host-0123", "base_url": address}),
        call("PUT", "/api/owner/models/roles/main", {"provider": "compatible", "model": "m", "base_url": address,
                                                     "window": 131072, "prices": {"input": "0", "output": "0"}})])
    return codes


def loaded_by_the_served_host(schema: PgSchema, tmp_path: Path) -> tuple[list[str], list[int]]:
    poison = tmp_path / "poison" / "brain"
    poison.mkdir(parents=True)
    (poison / "__init__.py").write_text(POISON, encoding="utf-8")
    ui = tmp_path / "ui"
    ui.mkdir()
    (ui / "chat.html").write_text("<!doctype html><title>chat</title>")
    (ui / "widget.js").write_text("console.log('widget')")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    paths = [str(tmp_path / "poison"), str(ROOT)] + [
        entry for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep)
        if entry and "clients/brain" not in entry.replace(os.sep, "/") and Path(entry).resolve() != ROOT]
    environ = {key: value for key, value in os.environ.items() if not key.startswith("AGENTOGAMI_") and key != "DATABASE_URL"}
    environ.update({
        "PYTHONPATH": os.pathsep.join(paths), "PYTHONDONTWRITEBYTECODE": "1",
        "AGENTOGAMI_DATABASE_URL": schema.url.render_as_string(hide_password=False), "AGENTOGAMI_CLIENT_ID": "c1",
        "AGENTOGAMI_ARTIFACTS_DIR": str(tmp_path / "blobs"), "AGENTOGAMI_CLIENT_ROOT": str(served_client(tmp_path, port)),
        "AGENTOGAMI_PORT": str(port), "AGENTOGAMI_UI_DIR": str(ui), KEY_VARIABLE: FAKE_KEY,
        "AGENTOGAMI_SECRET_ALLOW_LIST_TOKEN": TOKEN, "AGENTOGAMI_SECRET_ALLOW_LIST_SESSION": "s" * 48,
        "AGENTOGAMI_OWNER_ACCESS": str(tmp_path / "owner-access.json"),  # as the appliance runs it (step 3)
        "AGENTOGAMI_PROVIDER_KEYS": str(tmp_path / "provider-keys.json"),  # and its model screen (step 4)
        "AGENTOGAMI_MODEL_OVERLAY": str(tmp_path / "model-overlay.json"),
    })
    out = tmp_path / "modules.json"
    process = subprocess.Popen([sys.executable, "-c", WRAPPER, str(out)], env=environ, cwd=tmp_path,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    lines: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        assert process.stderr is not None
        for line in process.stderr:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()
    seen: list[str] = []
    try:
        deadline = time.monotonic() + 90
        while not any("host ready" in line for line in seen):
            line = lines.get(timeout=max(0.1, deadline - time.monotonic()))
            if line is None:
                raise AssertionError("the served host ended before it was ready:\n" + "".join(seen))
            seen.append(line)
        codes = drive(f"http://127.0.0.1:{port}")
        setup = next(line for line in seen if "owner setup code: " in line).split("owner setup code: ")[1].split()[0]
        codes.extend(change_model(f"http://127.0.0.1:{port}", setup))
        try:
            assert process.wait(timeout=60) == 75, "".join(seen)  # the model screen's restart, for the supervisor
        except subprocess.TimeoutExpired:
            process.send_signal(signal.SIGTERM)
            raise
        assert json.loads((tmp_path / "model-overlay.json").read_text())["roles"] == {"main": "owner-compatible:m"}
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    return json.loads(out.read_text(encoding="utf-8")), codes


@pytest.mark.postgres
@pytest.mark.slow
def test_the_served_host_loads_only_its_allowed_host_and_test_kit_modules(migrated: PgSchema, tmp_path: Path) -> None:
    modules, codes = loaded_by_the_served_host(migrated, tmp_path)
    # chat page, widget script, widget config, widget session, model list, run start, the run read back, MCP `initialize`; the owner's
    # setup, the console's overview, usage and tools, a key, the role moved (202: the host then exits 75)
    assert codes[:6] == [200, 200, 200, 201, 200, 202] and codes[7:] == [200, 201, 200, 200, 200, 204, 202] \
        and len(codes) == 14, codes
    assert not [m for m in modules if m == "brain" or m.startswith("brain.")]
    loaded, listed = watched(modules), allowed()
    assert listed == sorted(listed), "keep tests/fixtures/served_host_modules.txt sorted"
    extra = [m for m in loaded if m not in listed]
    gone = [m for m in listed if m not in loaded]
    assert not extra, f"the served host now loads modules outside its allow-list (review, then list them): {extra}"
    assert not gone, f"the served host no longer loads these listed modules: remove them from the list: {gone}"


def test_the_allow_list_check_refuses_a_module_outside_it() -> None:
    """The check's own attack case, without a database: a Studio module in the loaded set is outside the list."""
    listed = allowed()
    planted = sorted([*listed, "agentogami.hosts.product_routes"])
    assert "agentogami.hosts.product_routes" not in listed
    assert [m for m in watched(planted) if m not in listed] == ["agentogami.hosts.product_routes"]
