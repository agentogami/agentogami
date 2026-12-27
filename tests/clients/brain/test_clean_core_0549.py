"""T05.49, the seam: a second client runs on the core alone, with the brain package NOT importable.

The brain brings trusted host-side services (its workspace store, Studio's routes, its tool destinations). The core finds
them through the entry-point group `agentogami.services` (`agentogami/hosts/services.py`) and loads them lazily, only for a
client whose agent file lists the tools module an entry serves. These tests hold that boundary:

- every core module outside the recorded brain adapters imports with a poisoned `brain` (the import fails as in a venv
  without the package);
- a generated client goes through `agentogami new`, `agentogami check` and `agentogami test` in a process tree where `brain`
  cannot be imported (a poison package first on PYTHONPATH, no checkout path for the brain package);
- the host's API for a client that is not the brain mounts no Studio route.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.routing import iter_route_contexts

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / "tests" / "fixtures" / "core_imports_brain.txt"
POISON = (
    'raise ModuleNotFoundError("No module named \'brain\'", name="brain")  # a venv without the brain package\n'
)


def _poison(tmp_path: Path) -> Path:
    package = tmp_path / "poison" / "brain"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(POISON, encoding="utf-8")
    return tmp_path / "poison"


def _clean_environment(tmp_path: Path) -> dict[str, str]:
    """The environment of a venv that has the core and not the brain package: the poison first, then the core's checkout."""
    environment = os.environ.copy()
    for name in tuple(environment):
        if name.startswith("AGENTOGAMI_SECRET_") or name == "PYTEST_ADDOPTS":
            environment.pop(name)
    keep = [str(_poison(tmp_path)), str(ROOT)] + [
        entry for entry in environment.get("PYTHONPATH", "").split(os.pathsep)
        if entry and Path(entry).resolve() not in {ROOT, ROOT / "clients" / "brain" / "src", ROOT / "clients" / "brain"}
        and "clients/brain" not in entry.replace(os.sep, "/")
    ]
    environment.update(PYTHONPATH=os.pathsep.join(keep), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    return environment


def _recorded() -> dict[str, tuple[str, str]]:
    """path -> (kind, reason) of tests/fixtures/core_imports_brain.txt."""
    rows = {}
    for line in FIXTURE.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            path, kind, reason = (part.strip() for part in line.split("|", 2))
            rows[path] = (kind, reason)
    return rows


def _imports(tree: ast.AST) -> tuple[list[str], list[str]]:
    """(import-time, inside-a-function) dotted names; the body of `if TYPE_CHECKING:` is not an import."""
    top: list[str] = []
    lazy: list[str] = []

    def visit(node: ast.AST, in_function: bool) -> None:
        for child in ast.iter_child_nodes(node):
            test = getattr(child, "test", None)
            if isinstance(child, ast.If) and (getattr(test, "id", None) == "TYPE_CHECKING" or getattr(test, "attr", None) == "TYPE_CHECKING"):
                for other in child.orelse:
                    visit(ast.Module(body=[other], type_ignores=[]), in_function)
                continue
            inside = in_function or isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
            if isinstance(child, ast.Import):
                (lazy if inside else top).extend(alias.name for alias in child.names)
            elif isinstance(child, ast.ImportFrom) and child.level == 0 and child.module:
                (lazy if inside else top).extend([child.module] + [f"{child.module}.{alias.name}" for alias in child.names])
            visit(child, inside)

    visit(tree, False)
    return top, lazy


def _is_brain(name: str) -> bool:
    return name == "brain" or name.startswith("brain.")


def adapter_chains(loads_without: frozenset[str] = frozenset()) -> dict[str, str]:
    """Each core module that cannot import without the brain package, and what it imports that needs it, up to the package: those
    that import it at import time, and those that import one of those at import time, to a fixed point.
    `loads_without` names modules whose own import of the package may fail (a `try`), so they need it no more than their importers do."""
    found = {}
    for path in (ROOT / "agentogami").rglob("*.py"):
        name = ".".join(path.relative_to(ROOT).with_suffix("").parts)
        found[name[:-9] if name.endswith(".__init__") else name] = _imports(ast.parse(path.read_text(encoding="utf-8")))[0]
    closure = {name: f"{name} -> brain" for name, top in found.items()
               if name not in loads_without and any(_is_brain(item) for item in top)}
    grew = True
    while grew:
        grew = False
        for name, top in found.items():
            through = next((item for item in top if item in closure), None)
            if name not in closure and through is not None:
                closure[name] = f"{name} -> {closure[through]}"
                grew = True
    return closure


def adapter_closure() -> set[str]:
    return set(adapter_chains())


def test_the_modules_that_need_the_brain_package_are_exactly_the_recorded_adapters_and_what_imports_them() -> None:
    """Every row of the fixture is a real import of the package, with its kind; a module that imports another
    adapter at import time is itself an adapter, and none of those is reached by a generic module at import time."""
    recorded = _recorded()
    assert recorded and all(reason for _, reason in recorded.values())
    direct_adapters = {path[:-3].replace("/", ".") for path, (kind, _) in recorded.items() if kind == "adapter"}
    assert direct_adapters <= adapter_closure()
    assert {path for path, (kind, _) in recorded.items() if kind not in {"adapter", "lazy"}} == set()


def test_every_core_module_outside_the_adapters_imports_without_the_brain_package(tmp_path: Path) -> None:
    import json

    skip = sorted(adapter_closure())
    code = (
        "import importlib, pkgutil, sys, json\n"
        "import agentogami\n"
        "skip = set(json.loads(sys.argv[1]))\n"
        "failed = []\n"
        "for info in pkgutil.walk_packages(agentogami.__path__, 'agentogami.'):\n"
        "    if info.name in skip or info.name.endswith('.__main__') or info.name.startswith('agentogami.kernel.state.migrations.'):\n"
        "        continue\n"
        "    try:\n"
        "        importlib.import_module(info.name)\n"
        "    except BaseException as error:\n"
        "        failed.append((info.name, type(error).__name__, str(error)[:100]))\n"
        "print(json.dumps(failed))\n"
    )
    result = subprocess.run([sys.executable, "-c", code, json.dumps(skip)], cwd=tmp_path, env=_clean_environment(tmp_path),
                            capture_output=True, text=True, timeout=300)
    assert result.returncode == 0, result.stderr
    failed = json.loads(result.stdout.strip().splitlines()[-1])
    # fakes/capability_explosive raises on import by design ("a disabled capability must never be imported")
    failed = [item for item in failed if item[0] != "agentogami.testing.fakes.capability_explosive"]
    assert failed == [], "these core modules need the brain package to import: " + repr(failed)


@pytest.mark.slow
@pytest.mark.postgres
def test_a_generated_client_runs_new_check_and_test_with_the_brain_package_not_importable(tmp_path: Path, pg_schema) -> None:
    """Section 12.3's first steps for a client that is not the brain, in a process tree that cannot import `brain`."""
    environment = _clean_environment(tmp_path)
    environment["AGENTOGAMI_TEST_DATABASE_URL"] = os.environ["AGENTOGAMI_TEST_DATABASE_URL"]
    project = tmp_path / "second-client"

    def agentogami(*arguments: str, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        code = "import sys; from agentogami.hosts.cli import main; sys.exit(main(sys.argv[1:]))"
        return subprocess.run([sys.executable, "-B", "-c", code, *arguments], cwd=cwd, env=environment,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", timeout=timeout)

    probe = subprocess.run([sys.executable, "-c", "import brain"], cwd=tmp_path, env=environment, capture_output=True, text=True)
    assert probe.returncode != 0 and "No module named 'brain'" in probe.stderr, "the environment must not import brain"

    made = agentogami("new", "second-client", "--dir", str(project), cwd=tmp_path, timeout=120)
    assert made.returncode == 0, made.stdout
    secrets = {"AGENTOGAMI_SECRET_" + name: "offline-placeholder-" + name for name in ("ANTHROPIC_API_KEY", "REQUESTER", "REVIEWER")}
    secrets["AGENTOGAMI_SECRET_POSTGRES_DSN"] = environment["AGENTOGAMI_TEST_DATABASE_URL"]
    environment.update(secrets)
    checked = agentogami("check", "--env", "prod", cwd=project, timeout=120)
    assert checked.returncode == 0, checked.stdout
    tested = agentogami("test", "--env", "dev", cwd=project, timeout=600)
    assert tested.returncode == 0, tested.stdout[-4000:]
    assert "brain" not in {line.split("::")[0].split("/")[-1] for line in tested.stdout.splitlines() if "ModuleNotFound" in line}
    assert "ModuleNotFoundError" not in tested.stdout


def test_the_checkout_declares_the_brains_service_through_its_dist_info() -> None:
    from agentogami.hosts import services

    assert services.GROUP == "agentogami.services"
    assert [(entry.serves, entry.target) for entry in services.declared()] == [
        ("brain.kernel", "agentogami.hosts.brain:host_brain_deps")], "the checkout declares the brain's service"


@pytest.mark.postgres
def test_the_hosts_api_mounts_studios_routes_only_when_a_client_brought_the_product_layer(pg_schema, monkeypatch) -> None:
    import asyncio

    from agentogami.hosts import services
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.testing.reference.harness import ReferenceKernel

    async def paths(kernel):
        app = create_app(kernel, await authenticator_for(kernel))
        return {getattr(route, "path", "") for route in iter_route_contexts(app.routes)}

    # A1-01: the checkout declares the brain's entry, and the reference client does not list `brain.kernel`: no Studio routes
    brain_installed = ReferenceKernel(pg_schema)._drive(paths)
    # a client whose own entry asks for the product layer (the reference client's tools module, served by the brain's module)
    monkeypatch.setattr(services, "declared", lambda: (services.ServiceEntry(
        "agentogami.testing.reference.client.orders", "agentogami.hosts.brain:host_brain_deps"),))
    with_layer = ReferenceKernel(pg_schema)._drive(paths)
    monkeypatch.setattr(services, "declared", lambda: ())
    without = ReferenceKernel(pg_schema)._drive(paths)
    assert brain_installed == without, "the brain being installed gives another client no Studio routes"
    studio = with_layer - without
    assert any(path.startswith("/api/workspaces") for path in studio), "the checkout's product layer mounts Studio's routes"
    assert len(studio) > 20 and with_layer >= without, "the layer only adds routes"
    assert {"/api/healthz", "/api/runs/{run_id}", "/api/sessions/{session_id}/runs"} <= without, "the runs API is mounted either way"


@pytest.mark.postgres
def test_the_hosts_api_builds_without_importing_the_brain_package_when_no_client_brought_the_product_layer(
        pg_schema, monkeypatch) -> None:
    """The 503 handler for the workspace writer's `WorkspaceBusy` is registered only with the product layer (the only code
    that raises it): `create_app` of a deployment without the brain package never imports it (05.49). Plant:
    `from brain.ext.workspace import WorkspaceBusy` ahead of `if studio:` (found by the 79158cdf full suite)."""
    import sys

    from agentogami.hosts import services
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.kernel.state.advisory import LockBusy
    from agentogami.testing.reference.harness import ReferenceKernel

    monkeypatch.setattr(services, "declared", lambda: ())
    for name in {"brain", "brain.ext", "brain.ext.workspace"} | {n for n in sys.modules if n.startswith("brain.")}:
        monkeypatch.setitem(sys.modules, name, None)   # `import brain...` now raises ImportError, as in a venv without it

    async def handlers(kernel):
        return create_app(kernel, await authenticator_for(kernel)).exception_handlers

    found = ReferenceKernel(pg_schema)._drive(handlers)
    assert LockBusy in found, "the kernel's busy lock is a 503 either way"
