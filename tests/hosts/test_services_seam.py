"""The services seam (`agentogami.hosts.services`): the review's A1-01 and A1-02 (design 4.5, 12.2).

A1-01. The host opened the brain's product layer (workspace store, vault, Studio's routes) whenever ANY installed
distribution declared an `agentogami.services` entry, and it never asked which client the entry was for. A second client that
used the seam could not start without the brain package (`ModuleNotFoundError: brain`), and with the brain package
installed it got Studio's routes. The layer is now opened for the client whose own entry asks for it (the entry's module sets
`PRODUCT_LAYER = True`): the brain's entry, for a client that lists `brain.kernel`.

A1-02. A client that writes data binds its destination with its own deps factory, declared in its own package through the
same seam. The factory receives a resolver narrowed to the references its module declares (`SECRETS`), never the host's.

The real-process cases start `python -m agentogami.hosts` (`main` -> `_run` -> `serve` -> `kernel_factory` -> `create_app`
-> uvicorn) as a subprocess on a migrated schema, offline: no run is started, so no model is called. An installed
distribution is simulated as the review's probes did: a `*.dist-info/entry_points.txt` beside a module on `PYTHONPATH`, which
is where `pip install` puts one. The brain package is poisoned in the child unless a case puts its sources on the path.
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from wiring_harness import FAKE_KEY, KEY_VARIABLE, copy_client, edit_yaml

from agentogami.adapters.secrets import EnvSecretResolver
from agentogami.contracts import SecretErrorKind, SecretRef, SecretUnavailable
from agentogami.hosts import services
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.db import PgSchema, isolated_schema, run_async

ROOT = Path(__file__).resolve().parents[2]
BRAIN_SRC = ROOT / "clients" / "brain" / "src"
TOKEN = "services-seam-token-0123456789"
POISON = 'raise ModuleNotFoundError("No module named \'brain\'", name="brain")  # a venv without the brain package\n'

# A third client's trusted services, as its own package would ship them. The factory proves what it was given by writing
# it to the file the test names.
ACME_HOST = '''"""A third client's services (not the brain)."""
import json
import os
from pathlib import Path

from agentogami.api import SecretRef

SECRETS = (SecretRef(secret="acme-token"),)


async def deps(settings, client, secrets, *, products=None):
    seen = {"products": products is None, "client": client.spec.name}
    seen["declared"] = (await secrets.resolve(SecretRef(secret="acme-token"))).reveal()
    try:
        await secrets.resolve(SecretRef(secret="assist-minimal/dev/anthropic"))
        seen["other"] = "resolved"
    except Exception as error:  # the host's SecretUnavailable: it carries a kind, never a value
        seen["other"] = error.kind.value
    Path(os.environ["SEAM_PROOF"]).write_text(json.dumps(seen))
    return None
'''
IDLE_HOST = '''"""A third client's services that bring no product layer and need no secret."""


async def deps(settings, client, secrets, *, products=None):
    return None
'''


def install(site: Path, module: str, source: str, entries: dict[str, str]) -> Path:
    """`module` and a `*.dist-info` declaring `entries` (tools module -> `module:callable`) in `site`, as `pip install` leaves them."""
    site.mkdir(parents=True, exist_ok=True)
    (site / f"{module}.py").write_text(source, encoding="utf-8")
    info = site / f"{module.replace('_', '-')}-0.1.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {module.replace('_', '-')}\nVersion: 0.1\n", encoding="utf-8")
    lines = [f"[{services.GROUP}]", *(f"{name} = {target}" for name, target in entries.items())]
    (info / "entry_points.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return site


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


def served_client(tmp_path: Path, *, modules: list[str] | None = None) -> Path:
    """The example client (not the brain) with one staff token and its own tools module list."""
    root = copy_client(tmp_path)

    def deploy(data: dict) -> None:
        data.setdefault("identity", {})["tokens"] = [{"token": {"secret": "services-seam-token"}, "account": "c1",
                                                      "user": "staff", "scopes": ["text.read"], "roles": []}]

    edit_yaml(root / "deploy" / "dev.yaml", deploy)
    if modules is not None:
        edit_yaml(root / "agent.yaml", lambda spec: spec["tools"].update(modules=modules))
    return root


def host_environ(schema: PgSchema, tmp_path: Path, root: Path, paths: list[Path], *, brain: bool, extra: dict | None = None) -> dict:
    poison = tmp_path / "poison" / "brain"
    poison.mkdir(parents=True)
    (poison / "__init__.py").write_text(POISON, encoding="utf-8")
    inherited = [entry for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep)
                 if entry and "clients/brain" not in entry.replace(os.sep, "/") and Path(entry).resolve() != ROOT]
    ahead = [*map(str, paths), *([str(BRAIN_SRC)] if brain else [str(tmp_path / "poison")]), str(ROOT)]
    environ = {key: value for key, value in os.environ.items() if not key.startswith("AGENTOGAMI_") and key != "DATABASE_URL"}
    environ.update({
        "PYTHONPATH": os.pathsep.join([*ahead, *inherited]), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1",
        "AGENTOGAMI_DATABASE_URL": schema.url.render_as_string(hide_password=False), "AGENTOGAMI_CLIENT_ID": "c1",
        "AGENTOGAMI_ARTIFACTS_DIR": str(tmp_path / "blobs"), "AGENTOGAMI_CLIENT_ROOT": str(root), "AGENTOGAMI_PORT": "0",
        "AGENTOGAMI_BIND": "127.0.0.1", "AGENTOGAMI_DRAIN_S": "0.5", "AGENTOGAMI_SCAN_EVERY_S": "3600",
        KEY_VARIABLE: FAKE_KEY, "AGENTOGAMI_SECRET_SERVICES_SEAM_TOKEN": TOKEN, **(extra or {}),
    })
    return environ


def status_of(url: str) -> int:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": f"Bearer {TOKEN}"}), timeout=20) as answer:
            return answer.status
    except urllib.error.HTTPError as error:
        return error.code


def start(environ: dict, cwd: Path) -> tuple[int | None, str, int | None]:
    """Run the real host until it is ready (or ends): its exit code or None while it runs, its stderr, and the status of
    `GET /api/workspaces` (Studio's route) once it serves. The host is stopped with SIGTERM."""
    process = subprocess.Popen([sys.executable, "-B", "-u", "-m", "agentogami.hosts"], env=environ, cwd=cwd,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    lines: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        assert process.stderr is not None
        for line in process.stderr:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()
    seen: list[str] = []
    workspaces = None
    try:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            try:
                line = lines.get(timeout=1)
            except queue.Empty:
                continue
            if line is None:
                break
            seen.append(line)
            if "agentogami host ready" in line:
                base = line.split("API on ")[1].split()[0]
                workspaces = status_of(base + "/api/workspaces")
                break
    finally:
        if process.poll() is None:
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        else:
            process.wait()
    return (None if workspaces is not None else process.returncode), "".join(seen), workspaces


@pytest.mark.postgres
@pytest.mark.slow
def test_an_unrelated_services_entry_does_not_stop_a_client_without_the_brain_package(migrated: PgSchema, tmp_path: Path) -> None:
    """A1-01 V1: another client's distribution declares an entry; the brain package is not installed. The host used to end
    with `ModuleNotFoundError: brain` (exit 1) before it looked at which client the entry was for."""
    root = served_client(tmp_path)
    site = install(tmp_path / "site", "acme_host", IDLE_HOST, {"acme_agent.tools": "acme_host:deps"})
    code, log, workspaces = start(host_environ(migrated, tmp_path, root, [site], brain=False), tmp_path)
    assert code is None, log[-1500:]
    assert workspaces == 404, "no product layer: Studio's routes are not mounted"


@pytest.mark.postgres
@pytest.mark.slow
def test_the_brains_entry_gives_a_client_that_does_not_list_the_brain_no_studio_routes(migrated: PgSchema, tmp_path: Path) -> None:
    """A1-01 V2: the brain's sources (its dist-info) are installed with the host; the client does not list `brain.kernel`.
    The host used to mount Studio's routes (/api/workspaces answered 401) for it."""
    root = served_client(tmp_path)
    code, log, workspaces = start(host_environ(migrated, tmp_path, root, [], brain=True), tmp_path)
    assert code is None, log[-1500:]
    assert workspaces == 404, "the client did not ask for the brain's product layer"


@pytest.mark.postgres
@pytest.mark.slow
def test_a_clients_own_entry_runs_on_the_stock_host_with_a_narrowed_resolver(migrated: PgSchema, tmp_path: Path) -> None:
    """A1-01 and A1-02 together: the client that lists a tools module its own entry serves gets its factory called by the
    stock host, with no product layer and without the brain package, and the factory's resolver resolves the reference its
    module declares and refuses the host's other references (here the provider key)."""
    root = served_client(tmp_path)
    site = install(tmp_path / "site", "acme_host", ACME_HOST, {"tools": "acme_host:deps"})
    proof = tmp_path / "proof.json"
    environ = host_environ(migrated, tmp_path, root, [site], brain=False,
                           extra={"SEAM_PROOF": str(proof), "AGENTOGAMI_SECRET_ACME_TOKEN": "acme-secret-value"})
    code, log, workspaces = start(environ, tmp_path)
    assert code is None, log[-1500:]
    assert workspaces == 404
    assert json.loads(proof.read_text(encoding="utf-8")) == {
        "products": True, "client": "assist-minimal", "declared": "acme-secret-value", "other": "not_configured"}


# --- the gate, without a process --------------------------------------------------------------------------------------


def client_listing(*modules: str) -> SimpleNamespace:
    return SimpleNamespace(root=Path("/nowhere"), spec=SimpleNamespace(tools=SimpleNamespace(modules=list(modules))))


def test_product_services_are_opened_for_a_client_that_lists_the_brain_and_for_no_other() -> None:
    """The lane's checkout declares the brain's entry (its dist-info beside its sources). A client that lists `brain.kernel`
    gets the product layer; a client that does not, gets none, whatever the process has installed."""
    from agentogami.hosts.product import product_services

    assert [entry.serves for entry in services.declared()] == ["brain.kernel"]
    assert product_services(SimpleNamespace(client=client_listing("brain.kernel"))) is not None
    assert product_services(SimpleNamespace(client=client_listing("tools"))) is None


def test_an_entry_brings_the_product_layer_only_when_its_module_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    """A client's own entry (a module without `PRODUCT_LAYER`) brings none; the brain's module does."""
    from agentogami.hosts.product import product_services

    own = ModuleType("seam_own_services")
    monkeypatch.setitem(sys.modules, "seam_own_services", own)
    monkeypatch.setattr(services, "declared", lambda: (services.ServiceEntry("tools", "seam_own_services:deps"),))
    assert product_services(SimpleNamespace(client=client_listing("tools"))) is None
    own.PRODUCT_LAYER = True  # type: ignore[attr-defined]
    assert product_services(SimpleNamespace(client=client_listing("tools"))) is not None


def test_no_host_module_gates_on_any_entry_in_the_process() -> None:
    """The ratchet for A1-01: a host module asks about the client (`brings_product_layer`), never `available()`, which is
    true when ANY distribution declared an entry. Five places did, the four the review named and the kept-query reads."""
    import ast

    offenders = []
    for path in sorted((ROOT / "agentogami" / "hosts").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == "available":
                offenders.append(f"{path.name}:{node.lineno}")
    assert offenders == []


# --- A1-02: the resolver a client's factory is given ------------------------------------------------------------------


def test_a_clients_factory_is_given_only_the_references_its_module_declares(monkeypatch: pytest.MonkeyPatch) -> None:
    host = EnvSecretResolver({"AGENTOGAMI_SECRET_ACME_TOKEN": "acme-secret-value", "AGENTOGAMI_SECRET_DSN": "postgresql://secret"})
    asked: list[str] = []

    class Spy:
        async def resolve(self, ref: SecretRef):
            asked.append(ref.secret)
            return await host.resolve(ref)

    module = ModuleType("seam_acme_services")
    module.SECRETS = (SecretRef(secret="acme-token"),)  # type: ignore[attr-defined]
    got: dict = {}

    async def deps(settings, client, secrets, *, products=None):
        got["secrets"] = secrets
        return {"acme": (await secrets.resolve(SecretRef(secret="acme-token"))).reveal()}

    module.deps = deps  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "seam_acme_services", module)
    monkeypatch.setattr(services, "declared", lambda: (services.ServiceEntry("acme.tools", "seam_acme_services:deps"),))

    result = asyncio.run(services.host_client_deps(object(), client_listing("acme.tools"), Spy()))
    assert result == {"acme": "acme-secret-value"}
    assert not isinstance(got["secrets"], Spy), "the factory is not given the host's resolver"
    with pytest.raises(SecretUnavailable) as refused:
        asyncio.run(got["secrets"].resolve(SecretRef(secret="dsn")))
    assert refused.value.kind is SecretErrorKind.NOT_CONFIGURED and refused.value.name == "dsn"
    assert asked == ["acme-token"], "the host's resolver was never asked for the undeclared reference"


def test_a_clients_module_that_declares_no_references_gets_a_resolver_that_resolves_none(monkeypatch: pytest.MonkeyPatch) -> None:
    module = ModuleType("seam_idle_services")
    got: dict = {}

    async def deps(settings, client, secrets, *, products=None):
        got["secrets"] = secrets

    module.deps = deps  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "seam_idle_services", module)
    monkeypatch.setattr(services, "declared", lambda: (services.ServiceEntry("idle.tools", "seam_idle_services:deps"),))
    host = EnvSecretResolver({"AGENTOGAMI_SECRET_ANY": "value"})
    asyncio.run(services.host_client_deps(object(), client_listing("idle.tools"), host))
    with pytest.raises(SecretUnavailable):
        asyncio.run(got["secrets"].resolve(SecretRef(secret="any")))
