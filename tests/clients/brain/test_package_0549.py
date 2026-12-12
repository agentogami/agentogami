"""T05.49: client 1, the brain, is its own package in the agentogami repo (release.md row 05.49).

`clients/brain/` holds `pyproject.toml` (one exact core release), `agent.yaml`, `deploy/{dev,prod}.yaml`, `app.py`
and the package source `src/brain/` (the old `agentogami/ext/`, `agentogami/buildspec.py` and the engine table). The move is
`tools/move_0549.py`; these tests hold what it promises: the pin, the wheel, the entry point of its services, the CLI path
without the package, and that the core does not ship or name the product any more (the seam itself is held by
tests/clients/brain/test_clean_core_0549.py). The import rule (the ratchet at 0) is `tests/test_client_boundary.py`;
`scan_client` reading the folder is `tests/clients/test_brain_client.py::test_client_folder_scan_is_clean`.
"""

from __future__ import annotations

import ast
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import zipfile
from email.parser import Parser
from pathlib import Path

import pytest
import yaml
from packaging.requirements import Requirement

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]

ROOT = Path(__file__).resolve().parents[3]
CLIENT = ROOT / "clients" / "brain"
SRC = CLIENT / "src"
PACKAGE = SRC / "brain"
CORE_VERSION = re.search(r'__version__ = "([^"]+)"', (ROOT / "agentogami" / "_version.py").read_text(encoding="utf-8")).group(1)


def _manifest() -> dict:
    return tomllib.loads((CLIENT / "pyproject.toml").read_text(encoding="utf-8"))


def test_the_package_pins_one_exact_core_release_and_uses_the_repo_path_in_development() -> None:
    manifest = _manifest()
    requirements = [Requirement(text) for text in manifest["project"]["dependencies"]]
    assert [r.name for r in requirements] == ["agentogami"], "the brain pins the core and nothing else (the SDKs come with it)"
    [core] = requirements
    assert core.extras == {"kernel", "service"}
    assert [(s.operator, s.version) for s in core.specifier] == [("==", CORE_VERSION)], "one exact core release (X.Y.Z)"
    assert manifest["project"]["version"] == CORE_VERSION
    # Deep Agents libs/code/pyproject.toml:tool.uv.sources: the repo path in development
    assert manifest["tool"]["uv"]["sources"]["agentogami"] == {"path": "../..", "editable": True}


def test_the_client_folder_holds_the_files_the_spec_names() -> None:
    for name in ("pyproject.toml", "agent.yaml", "app.py", "deploy/dev.yaml", "deploy/prod.yaml", ".importlinter"):
        assert (CLIENT / name).is_file(), name
    assert (PACKAGE / "__init__.py").is_file() and (PACKAGE / "kernel.py").is_file()
    agent = yaml.safe_load((CLIENT / "agent.yaml").read_text(encoding="utf-8"))
    assert agent["tools"]["modules"] == ["brain.kernel"]
    assert agent["profile"] == "operator"  # The brain's composition is `operator`


def test_the_product_is_gone_from_the_core_package() -> None:
    core = ROOT / "agentogami"
    assert not (core / "ext").exists() and not (core / "buildspec.py").exists()
    assert not (core / "data" / "engine-table.json").exists()
    assert (core / "data" / "card-graph.json").is_file(), "the compiler's data stays with the core (buildspec_schema)"
    named = []
    for path in sorted(p for top in ("agentogami", "tests", "tests_e2e", "scripts", "tools", "clients") for p in (ROOT / top).rglob("*.py")
                       if "node_modules" not in p.parts and "__pycache__" not in p.parts):
        if path == Path(__file__) or path.name == "move_0549.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            modules = ([a.name for a in node.names] if isinstance(node, ast.Import)
                       else [node.module or ""] if isinstance(node, ast.ImportFrom) and node.level == 0 else [])
            named += [f"{path.relative_to(ROOT)}: {m}" for m in modules if m == "agentogami.ext" or m.startswith("agentogami.ext.")
                      or m == "agentogami.buildspec"]
    assert named == []


def test_app_py_starts_the_core_host_for_this_folder_and_imports_nothing_from_agentogami(monkeypatch) -> None:
    source = (CLIENT / "app.py").read_text(encoding="utf-8")
    imported = {a.name for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Import) for a in n.names} | {
        n.module for n in ast.walk(ast.parse(source)) if isinstance(n, ast.ImportFrom) and n.module}
    assert not [m for m in imported if m.split(".")[0] == "agentogami"], "the client rule: agentogami.api only"
    spec = importlib.util.spec_from_file_location("brain_app_0549", CLIENT / "app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls = []
    monkeypatch.delenv("AGENTOGAMI_CLIENT_ROOT", raising=False)
    monkeypatch.setenv("PYTHONPATH", "elsewhere")  # restored by monkeypatch; app.py puts src/ before it
    monkeypatch.setattr(os, "execv", lambda path, argv: calls.append((path, argv)))
    module.main([])
    assert calls == [(sys.executable, [sys.executable, "-m", "agentogami.hosts"])]
    assert os.environ["AGENTOGAMI_CLIENT_ROOT"] == str(CLIENT)
    assert os.environ["PYTHONPATH"] == os.pathsep.join([str(SRC), "elsewhere"])
    # app.py set it outside monkeypatch. A `monkeypatch.delenv` here would record that value and put it back at teardown,
    # so every later test of the process would read the brain's folder as the client root (it made `agentogami dev`'s
    # test serve the brain instead of its own project).
    os.environ.pop("AGENTOGAMI_CLIENT_ROOT")


@pytest.mark.slow
def test_the_brain_wheel_builds_offline_with_its_modules_its_data_and_the_exact_pin(tmp_path: Path) -> None:
    if importlib.util.find_spec("setuptools") is None:
        pytest.fail("setuptools is not importable, so the wheel cannot be built offline: pip install -e . --group dev")
    work = tmp_path / "brain"
    shutil.copytree(CLIENT, work, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "docs", "skills"))
    done = subprocess.run(
        [sys.executable, "-m", "pip", "wheel", ".", "--no-deps", "--no-build-isolation", "--no-index", "--quiet", "-w", str(tmp_path / "dist")],
        cwd=work, capture_output=True, text=True, timeout=300,
        env={**os.environ, "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_INPUT": "1"},
    )
    assert done.returncode == 0, done.stdout + done.stderr
    (built,) = (tmp_path / "dist").glob("agentogami_brain-*.whl")
    with zipfile.ZipFile(built) as wheel:
        shipped = set(wheel.namelist())
        (name,) = (n for n in shipped if n.endswith(".dist-info/METADATA"))
        metadata = Parser().parsestr(wheel.read(name).decode("utf-8"))
    sources = {p.relative_to(SRC).as_posix() for p in PACKAGE.rglob("*.py") if "__pycache__" not in p.parts}
    assert sources and not sources - shipped, f"the brain wheel does not ship: {sorted(sources - shipped)}"
    assert "brain/data/engine-table.json" in shipped and "brain/tests/__init__.py" in shipped
    assert not [n for n in shipped if n.startswith(("agentogami/", "clients/", "tests/"))]
    assert metadata["Name"] == "agentogami-brain" and metadata["Version"] == CORE_VERSION
    assert metadata.get_all("Requires-Dist") == [f"agentogami[kernel,service]=={CORE_VERSION}"]


def test_the_package_declares_its_service_once_in_pyproject_and_once_in_the_checkout_dist_info() -> None:
    """The core finds a client's host services through the entry-point group `agentogami.services` (hosts/services.py). The
    brain declares the entry in its pyproject (an installed distribution) and, for a checkout, in a `*.dist-info` folder
    beside its sources, where importlib.metadata finds it; the two are the same entry."""
    declared = _manifest()["project"]["entry-points"]["agentogami.services"]
    assert declared == {"brain.kernel": "agentogami.hosts.brain:host_brain_deps"}
    [dist_info] = SRC.glob("agentogami_brain-*.dist-info")
    import configparser

    parser = configparser.ConfigParser(delimiters=("=",))
    parser.optionxform = str
    parser.read(dist_info / "entry_points.txt", encoding="utf-8")
    assert dict(parser["agentogami.services"]) == declared
    module, _, name = declared["brain.kernel"].partition(":")
    assert callable(getattr(importlib.import_module(module), name))


def test_the_agentogami_cli_and_the_core_it_reaches_import_without_the_brain_package() -> None:
    """`agentogami new`, `check`, `test`, `inspect` and `package`, the client template, `agentogami.api` and compose run for a
    client that is not the brain (the wheel smoke runs them in a clean venv). Nothing on that path may need `brain`."""
    modules = ["agentogami.api", "agentogami.hosts.cli", "agentogami.hosts.check", "agentogami.hosts.client", "agentogami.hosts.new",
               "agentogami.hosts.test", "agentogami.hosts.inspect_run", "agentogami.hosts.package", "agentogami.adapters.secrets",
               "agentogami.kernel.compose", "agentogami.testing.pytest_plugin",
               # since the services seam also the host, its API and wiring, and the conformance kit that `agentogami test` runs
               "agentogami.hosts.api", "agentogami.hosts.wiring", "agentogami.hosts.services", "agentogami.testing.conformance.migrations",
               "agentogami.testing.conformance.native", "agentogami.testing.conformance.composition"]
    code = (
        "import importlib, sys\n"
        "sys.modules['brain'] = None  # an import of the brain package fails, as in a venv without it\n"
        f"for name in {modules!r}:\n    importlib.import_module(name)\n"
        "print('ok')\n"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0 and result.stdout.strip() == "ok", result.stderr
