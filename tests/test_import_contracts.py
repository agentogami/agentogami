"""T00.7 (spec 00 §6, work item 00.10): the import-linter contracts hold.

`.importlinter` at the repo root holds the layer rules that are true of the legacy code today
(spec 00 §4), and the kernel layers of design §4.5 (switched on by work item 02.10). CI runs
`lint-imports` as its own job too. This test is the local twin: a broken contract, or a broken
config, fails the suite instead of waiting for CI.

It runs the real command in a subprocess, from the repo root, as CI does. import-linter's exact pin
is in the dev group of pyproject.toml, which every CI cell and worktree venv installs, so a missing
import-linter is a broken environment: the tests fail and say how to fix it, never skip.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _import_linter_installed() -> None:
    if importlib.util.find_spec("importlinter") is None:
        pytest.fail("import-linter is not installed, so T00.7 cannot run: install the dev group: "
                    "pip install -e . --group dev")

# The console script's entry point, run with this interpreter: it works the same on Windows and Linux
# and never picks up another environment's `lint-imports`.
_ENTRY = "from importlinter.cli import lint_imports_command; lint_imports_command()"


def _lint_imports(config: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _ENTRY, "--config", str(config), "--no-cache"],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=300,
    )


def test_import_contracts_hold():
    """T00.7: `lint-imports` on the repo's own `.importlinter` exits 0."""
    result = _lint_imports(REPO / ".importlinter")
    assert result.returncode == 0, f"lint-imports failed:\n{result.stdout}\n{result.stderr}"


def test_a_violated_contract_fails_the_run(tmp_path):
    """The check can fail: a contract the code violates gives a non-zero exit, never a silent pass.

    `agentogami.api` imports `agentogami.contracts` (the client surface re-exports the frozen contract
    types), so forbidding exactly that import must break the contract.
    """
    config = tmp_path / ".importlinter"
    config.write_text(
        "[importlinter]\n"
        "root_package = agentogami\n"
        "\n"
        "[importlinter:contract:deliberately-violated]\n"
        "name = Deliberately violated: api must not import contracts\n"
        "type = forbidden\n"
        "source_modules =\n"
        "    agentogami.api\n"
        "forbidden_modules =\n"
        "    agentogami.contracts\n",
        encoding="utf-8",
    )
    result = _lint_imports(config)
    assert result.returncode != 0, f"a violated contract passed:\n{result.stdout}"
    assert "BROKEN" in result.stdout, result.stdout
    assert "agentogami.api" in result.stdout, result.stdout


def test_a_lazy_ext_import_in_the_root_package_breaks_the_rules(tmp_path):
    """Batch 1 review, finding 2: a lazy `brain.ext` import planted in `agentogami/__init__.py`
    passed every contract, because the module-by-name contract of the day listed the core modules and not the root.
    On a copy of the tree, the planted import must break `root-does-not-import-the-client`."""
    import shutil

    shutil.copytree(REPO / "agentogami", tmp_path / "agentogami", ignore=shutil.ignore_patterns("__pycache__"))
    init = tmp_path / "agentogami" / "__init__.py"
    init.write_text(
        init.read_text(encoding="utf-8") + "\n\ndef _planted():\n    import brain  # noqa: F401\n",
        encoding="utf-8",
    )
    shutil.copy(REPO / ".importlinter", tmp_path / ".importlinter")
    result = subprocess.run(
        [sys.executable, "-c", _ENTRY, "--config", str(tmp_path / ".importlinter"), "--no-cache"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode != 0, f"the planted import passed:\n{result.stdout}"
    assert "The root package never imports the brain package BROKEN" in result.stdout, result.stdout
