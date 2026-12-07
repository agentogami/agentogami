"""T03.01: import-linter enforces the writer map of migration 0002 (work item 03.01; spec 03 section 5 row
03.01: "only dispatch writes `operations`, only policy writes `approvals`, `session_grants` and
`policy_revisions`, only runtime writes `runs`"; `.importlinter`, block 5).

import-linter sees imports, not writes, so the map is held by two checks that cover each other:

- the DML scan (`single_writer_scan.py`, `test_state_single_writer.py`, 02.13): kernel DML on a table
  sits only in its writer's package. It holds all five tables of the row above;
- two `forbidden` contracts in `.importlinter`: the modules that hold the row writes of `operations`
  (dispatch's `operation_rows`) and of `approvals` and `session_grants` (policy's `approval_rows` and
  `grant_rows`) are imported by no other component, directly. A component may still call the writer's
  own functions (a module of the writer's package that imports its row module), which is how the map
  is meant to be used, so indirect imports are allowed. `runs` and `policy_revisions` need no contract
  of their own: the kernel layers already keep runtime away from everything but `hosts`, and compose
  calls policy's `record_revision`, the writer's own function, by design (02.81).

The tests here run the contracts' exact text on a synthetic tree (a clean tree keeps both; each planted
import of a row module from another component breaks the right one) and check that they stay written.
The real tree is linted by `tests/test_import_contracts.py` (T00.7), which fails on any broken contract.

Pattern from tests/contracts/test_contracts_imports.py (T01.09: `_sections`, `_synthetic_kernel`,
`test_a_planted_kernel_import_breaks_its_contract`), itself after hermes-agent@0a374d167
tests/pm/test_no_lazy_deps.py:test_checker_outcomes (a table of sources and the planted import that must fail).
"""

from __future__ import annotations

import configparser
import io
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
IMPORTLINTER = REPO / ".importlinter"
WRITER_MAP_RULES = ("operation-rows-only-in-dispatch", "approval-rows-only-in-policy")
COMPONENTS = ("compose", "runtime", "gateway", "dispatch", "context", "policy", "budget", "events", "state")
_ENTRY = "from importlinter.cli import lint_imports_command; lint_imports_command()"


def _contracts() -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(IMPORTLINTER.read_text(encoding="ascii"))
    return parser


def _contract(contract_id: str) -> configparser.SectionProxy:
    return _contracts()[f"importlinter:contract:{contract_id}"]


def _lines(value: str) -> set[str]:
    return {line.strip() for line in value.splitlines() if line.strip()}


def _config(root: Path) -> Path:
    """The `[importlinter]` header and only the writer-map contracts, as the real file has them."""
    parser = _contracts()
    out = configparser.ConfigParser(interpolation=None)
    out["importlinter"] = dict(parser["importlinter"])
    for contract_id in WRITER_MAP_RULES:
        out[f"importlinter:contract:{contract_id}"] = dict(parser[f"importlinter:contract:{contract_id}"])
    buffer = io.StringIO()
    out.write(buffer)
    config = root / ".importlinter"
    config.write_text(buffer.getvalue(), encoding="ascii")
    return config


def _module(root: Path, relpath: str, body: str = "") -> None:
    path = root / "agentogami" / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text((path.read_text(encoding="utf-8") if path.exists() else "") + body, encoding="utf-8")


# A clean tree: each row module is imported only by its own package, and the other components reach the
# tables through the writer's own functions (`dispatch/ask.py` calls policy's `approvals.request`, which
# imports `approval_rows`: an indirect import, allowed).
CLEAN = {
    "dispatch/operation_rows.py": "import agentogami.kernel.state\n",
    "dispatch/admission.py": "from agentogami.kernel.dispatch import operation_rows\n",
    "dispatch/ask.py": "from agentogami.kernel.policy import approvals\nfrom agentogami.kernel.dispatch import operation_rows\n",
    "policy/approval_rows.py": "import agentogami.kernel.state\n",
    "policy/grant_rows.py": "import agentogami.kernel.state\n",
    "policy/approvals.py": "from agentogami.kernel.policy import approval_rows, grant_rows\n",
    "runtime/resume.py": "from agentogami.kernel.policy import approvals\n",
    "hosts/routes.py": "import agentogami.kernel.policy.approvals\nimport agentogami.kernel.dispatch.admission\n",
}


def _synthetic_tree(root: Path) -> None:
    _module(root, "__init__.py")
    for relpath in ("hosts", "kernel", *(f"kernel/{c}" for c in COMPONENTS)):
        _module(root, f"{relpath}/__init__.py")
    for relpath, body in CLEAN.items():
        _module(root, relpath if relpath.startswith("hosts/") else f"kernel/{relpath}", body)


def _lint(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _ENTRY, "--config", str(_config(root)), "--no-cache"],
        cwd=root, capture_output=True, text=True, timeout=300,
    )


def _flat(result: subprocess.CompletedProcess[str]) -> str:
    return " ".join(result.stdout.split())


def test_the_writer_map_contracts_are_written() -> None:
    """Both contracts are active in `.importlinter`, forbid exactly their row modules, and list every
    component but the writer (and `hosts`) as a source, with indirect imports allowed."""
    expected = {
        "operation-rows-only-in-dispatch": ("dispatch", {"agentogami.kernel.dispatch.operation_rows"}),
        "approval-rows-only-in-policy": (
            "policy", {"agentogami.kernel.policy.approval_rows", "agentogami.kernel.policy.grant_rows",
                       "agentogami.kernel.policy.approval_rule_rows"},  
        ),
    }
    for contract_id, (writer, rows) in expected.items():
        contract = _contract(contract_id)
        assert contract["type"] == "forbidden", contract_id
        assert _lines(contract["forbidden_modules"]) == rows, contract_id
        sources = {"agentogami.hosts", *(f"agentogami.kernel.{c}" for c in COMPONENTS if c != writer)}
        assert _lines(contract["source_modules"]) == sources, contract_id
        assert contract["allow_indirect_imports"].strip() == "True", contract_id
        for row_module in rows:  # the module the contract protects is real, so the contract is not vacuous
            assert (REPO / (row_module.replace(".", "/") + ".py")).is_file(), row_module


def test_a_clean_tree_keeps_the_writer_map_contracts(tmp_path: Path) -> None:
    """The contracts' exact text passes on a tree where each row module is imported only inside its
    writer's package, and other components call the writer's own functions."""
    _synthetic_tree(tmp_path)
    result = _lint(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Contracts: 2 kept, 0 broken." in _flat(result), result.stdout


@pytest.mark.parametrize(
    ("path", "planted", "contract_id", "message"),
    [
        pytest.param(
            "kernel/runtime/planted.py", "from agentogami.kernel.dispatch import operation_rows\n",
            "operation-rows-only-in-dispatch",
            "agentogami.kernel.runtime.planted -> agentogami.kernel.dispatch.operation_rows", id="runtime-writes-operations"),
        pytest.param(
            "hosts/planted.py", "def _lazy():\n    import agentogami.kernel.dispatch.operation_rows\n",
            "operation-rows-only-in-dispatch",
            "agentogami.hosts.planted -> agentogami.kernel.dispatch.operation_rows", id="hosts-lazily-writes-operations"),
        pytest.param(
            "kernel/dispatch/planted.py", "from agentogami.kernel.policy.approval_rows import insert_approval\n",
            "approval-rows-only-in-policy",
            "agentogami.kernel.dispatch.planted -> agentogami.kernel.policy.approval_rows", id="dispatch-writes-approvals"),
        pytest.param(
            "kernel/compose/planted.py", "import agentogami.kernel.policy.grant_rows\n",
            "approval-rows-only-in-policy",
            "agentogami.kernel.compose.planted -> agentogami.kernel.policy.grant_rows", id="compose-writes-session-grants"),
    ],
)
def test_a_forbidden_row_import_breaks_the_writer_map(
    tmp_path: Path, path: str, planted: str, contract_id: str, message: str
) -> None:
    """The plant of T03.01, "a forbidden import": a component other than the writer imports a row module,
    and the contract that owns it is broken, naming the import."""
    _synthetic_tree(tmp_path)
    _module(tmp_path, path, planted)
    result = _lint(tmp_path)
    assert result.returncode != 0, f"the planted import passed:\n{result.stdout}"
    assert f"{_contract(contract_id)['name']} BROKEN" in _flat(result), result.stdout
    assert message in _flat(result), result.stdout
