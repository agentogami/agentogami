"""T04.01: the import rules of the capability substrate (work item 04.01; spec 04 README R1, "Done when:
Contracts run in CI"; design section 4.4 L329, section 4.5 L352; `.importlinter`, block 5).

- The kernel and the contracts never import `agentogami.capabilities` (`capabilities-not-imported-by-kernel`);
  `pydantic_ai_harness` is imported only by `agentogami/capabilities/<x>/adapter.py` (`harness-only-in-adapters`);
  and a capability's `descriptor` module imports no `pydantic_ai_harness` (`descriptors-import-no-harness`).
  import-linter keeps all three whether or not `pydantic_ai_harness` is installed (it is not, today) and
  whether or not a capability package exists yet: the tests run the block's exact text on a synthetic tree, a
  clean one and one with each planted import, and on the real tree.
- import-linter 2.15 cannot name `pydantic_ai.capabilities`: "subpackages of external packages are not valid"
  (`.importlinter`, block 5 "Limit"). So a descriptor's other half, no SDK capability code (`pydantic_ai.capabilities`,
  `pydantic_ai.AgentCapability`, `pydantic_ai.CapabilityFunc`), is an AST scan of `agentogami/`, in the pattern of
  tests/kernel/gateway/test_gateway_choke_point.py. The same scan finds a dynamic import of the Harness by a
  literal string, which import-linter cannot see, outside an adapter.
"""

from __future__ import annotations

import ast
import configparser
import io
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PACKAGE = REPO / "agentogami"
IMPORTLINTER = REPO / ".importlinter"
_ENTRY = "from importlinter.cli import lint_imports_command; lint_imports_command()"

RULES = ("capabilities-not-imported-by-kernel", "harness-only-in-adapters", "descriptors-import-no-harness")

HARNESS = "pydantic_ai_harness"
SDK = "pydantic_ai"
SDK_CAPABILITY_MODULE = "pydantic_ai.capabilities"
# What `pydantic_ai` exposes as capability code, besides its `capabilities` package (pydantic_ai/__init__.py).
SDK_CAPABILITY_NAMES = frozenset({"capabilities", "AgentCapability", "CapabilityFunc"})
_DYNAMIC_IMPORTS = frozenset({"__import__", "import_module"})


# --- the import-linter side ---------------------------------------------------------------------


def _lint_imports(config: Path, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _ENTRY, "--config", str(config), "--no-cache"],
        cwd=cwd, capture_output=True, text=True, timeout=300,
    )


def _flat(result: subprocess.CompletedProcess[str]) -> str:
    """The output on one line per run of whitespace: import-linter wraps a long contract name."""
    return " ".join(result.stdout.split())


def _contracts() -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(IMPORTLINTER.read_text(encoding="ascii"))
    return parser


def _name(contract_id: str) -> str:
    return _contracts()[f"importlinter:contract:{contract_id}"]["name"]


def _config(root: Path) -> Path:
    """The header and only the substrate rules of the real `.importlinter`, as a file in *root*."""
    parser = _contracts()
    out = configparser.ConfigParser(interpolation=None)
    out["importlinter"] = dict(parser["importlinter"])
    for contract_id in RULES:
        out[f"importlinter:contract:{contract_id}"] = dict(parser[f"importlinter:contract:{contract_id}"])
    buffer = io.StringIO()
    out.write(buffer)
    config = root / ".importlinter"
    config.write_text(buffer.getvalue(), encoding="ascii")
    return config


def _write(root: Path, relpath: str, body: str, *, append: bool = False) -> None:
    path = root / "agentogami" / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    for folder in path.relative_to(root).parents:  # every folder on the way is a package
        init = root / folder / "__init__.py"
        if folder.parts and not init.exists():
            init.write_text("", encoding="utf-8")
    before = path.read_text(encoding="utf-8") if append and path.exists() else ""
    path.write_text(before + body, encoding="utf-8")


# A clean tree: the host imports the catalog; two capabilities, each with a descriptor that imports only the
# contracts and an adapter that imports the Harness (the one place that may).
CLEAN = {
    "__init__.py": "",
    "contracts.py": '"""A leaf."""\n',
    "kernel/__init__.py": "",
    "kernel/compose/__init__.py": "",
    "hosts/__init__.py": "",
    "hosts/wiring.py": "from agentogami.capabilities.catalog import CATALOG\n",
    "capabilities/__init__.py": "",
    "capabilities/catalog.py": "CATALOG = {}\n",
    "capabilities/clean/__init__.py": "",
    "capabilities/clean/descriptor.py": "import agentogami.contracts\n",
    "capabilities/clean/adapter.py": "import pydantic_ai_harness\nfrom pydantic_ai_harness import Thing\n",
    "capabilities/other/__init__.py": "",
    # A descriptor's `build` reaches its own adapter, which imports the Harness: allowed (the rule is direct imports).
    "capabilities/other/descriptor.py": "import agentogami.contracts\n\n\ndef build():\n    from agentogami.capabilities.other import adapter\n",
    "capabilities/other/adapter.py": "import pydantic_ai_harness.sub\n",
}


def _clean_tree(root: Path) -> None:
    for relpath, body in CLEAN.items():
        _write(root, relpath, body)


def test_the_substrate_rules_are_written_in_the_config() -> None:
    parser = _contracts()
    kernel = parser["importlinter:contract:capabilities-not-imported-by-kernel"]
    assert kernel["type"] == "forbidden"
    assert set(kernel["source_modules"].split()) == {"agentogami.kernel", "agentogami.contracts"}
    assert kernel["forbidden_modules"].split() == ["agentogami.capabilities"]
    harness = parser["importlinter:contract:harness-only-in-adapters"]
    assert harness["type"] == "forbidden"
    assert harness["source_modules"].split() == ["agentogami"]
    assert harness["forbidden_modules"].split() == [HARNESS]
    assert harness["ignore_imports"].split() == ["agentogami.capabilities.*.adapter", "->", HARNESS]
    descriptors = parser["importlinter:contract:descriptors-import-no-harness"]
    assert descriptors["source_modules"].split() == ["agentogami.capabilities.*.descriptor"]
    assert descriptors["forbidden_modules"].split() == [HARNESS]


def test_a_clean_substrate_keeps_its_three_rules(tmp_path: Path) -> None:
    """The block's exact text passes on a tree with two capabilities whose adapters import the Harness
    (installed or not), and whose host imports the catalog."""
    _clean_tree(tmp_path)
    result = _lint_imports(_config(tmp_path), tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Contracts: 3 kept, 0 broken." in _flat(result), result.stdout


def test_the_rules_hold_before_any_capability_exists(tmp_path: Path) -> None:
    """Today's tree: `agentogami.capabilities` holds only the catalog, no `<x>/adapter.py` or `<x>/descriptor.py`,
    and `pydantic_ai_harness` is imported nowhere. The wildcard source and the wildcard ignore match nothing,
    and the rules must still pass (and, below, still bite)."""
    for relpath, body in CLEAN.items():
        if not relpath.startswith(("capabilities/clean", "capabilities/other")):
            _write(tmp_path, relpath, body)
    result = _lint_imports(_config(tmp_path), tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Contracts: 3 kept, 0 broken." in _flat(result), result.stdout


VIOLATIONS = [
    pytest.param(
        "kernel/compose/planted.py", "from agentogami.capabilities.catalog import CATALOG\n",
        "capabilities-not-imported-by-kernel", "agentogami.kernel.compose.planted -> agentogami.capabilities.catalog",
        id="compose-imports-the-catalog"),
    pytest.param(
        "kernel/compose/planted.py", "def _lazy():\n    import agentogami.capabilities.clean.descriptor\n",
        "capabilities-not-imported-by-kernel", "agentogami.kernel.compose.planted -> agentogami.capabilities.clean.descriptor",
        id="kernel-lazily-imports-a-capability"),
    pytest.param(
        "kernel/compose/planted.py", "import agentogami.shared\n",
        "capabilities-not-imported-by-kernel", "agentogami.kernel.compose.planted -> agentogami.shared",
        id="kernel-reaches-a-capability-through-another-module"),
    pytest.param(
        "contracts.py", "import agentogami.capabilities\n",
        "capabilities-not-imported-by-kernel", "agentogami.contracts is not allowed to import agentogami.capabilities",
        id="contracts-imports-capabilities"),
    pytest.param(
        "kernel/compose/planted.py", "import pydantic_ai_harness\n",
        "harness-only-in-adapters", "agentogami.kernel.compose.planted -> pydantic_ai_harness", id="kernel-imports-the-harness"),
    pytest.param(
        "hosts/planted.py", "from pydantic_ai_harness import Thing\n",
        "harness-only-in-adapters", "agentogami.hosts.planted -> pydantic_ai_harness", id="host-imports-the-harness"),
    pytest.param(
        "testing/planted.py", "def _lazy():\n    import pydantic_ai_harness.sub\n",
        "harness-only-in-adapters", "agentogami.testing.planted -> pydantic_ai_harness", id="testing-lazily-imports-the-harness"),
    pytest.param(
        "capabilities/clean/helpers.py", "import pydantic_ai_harness\n",
        "harness-only-in-adapters", "agentogami.capabilities.clean.helpers -> pydantic_ai_harness",
        id="a-capability-module-that-is-not-its-adapter"),
    pytest.param(
        "capabilities/clean/adapter_helpers.py", "import pydantic_ai_harness\n",
        "harness-only-in-adapters", "agentogami.capabilities.clean.adapter_helpers -> pydantic_ai_harness",
        id="a-name-that-only-starts-with-adapter"),
    pytest.param(
        "capabilities/clean/descriptor.py", "from pydantic_ai_harness import Thing\n",
        "descriptors-import-no-harness", "agentogami.capabilities.clean.descriptor is not allowed to import pydantic_ai_harness",
        id="descriptor-imports-the-harness"),
    pytest.param(
        "capabilities/other/descriptor.py", "def _lazy():\n    import pydantic_ai_harness\n",
        "descriptors-import-no-harness", "agentogami.capabilities.other.descriptor -> pydantic_ai_harness",
        id="descriptor-lazily-imports-the-harness"),
]


@pytest.mark.parametrize(("path", "planted", "contract_id", "message"), VIOLATIONS)
def test_a_planted_import_breaks_its_contract(tmp_path: Path, path: str, planted: str, contract_id: str, message: str) -> None:
    """Each planted import breaks the contract that owns it, and the output names the importer."""
    _clean_tree(tmp_path)
    _write(tmp_path, "shared.py", "import agentogami.capabilities.catalog\n")  # a module outside every layer
    _write(tmp_path, path, planted, append=True)
    result = _lint_imports(_config(tmp_path), tmp_path)
    assert result.returncode != 0, f"the planted import passed:\n{result.stdout}"
    assert f"{_name(contract_id)} BROKEN" in _flat(result), result.stdout
    assert message in _flat(result), result.stdout


def test_the_real_tree_keeps_the_substrate_rules() -> None:
    """The real tree and the real `.importlinter`: the three rules are active contracts and kept."""
    result = _lint_imports(IMPORTLINTER, REPO)
    assert result.returncode == 0, result.stdout + result.stderr
    for contract_id in RULES:
        assert f"{_name(contract_id)} KEPT" in _flat(result), result.stdout
    assert "0 broken" in _flat(result), result.stdout


# --- the AST side: what import-linter cannot name or see -----------------------------------------


def _bound_names(tree: ast.AST) -> dict[str, str]:
    """The dotted path each name denotes, for the names an import binds to `pydantic_ai` or below."""
    bound: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == SDK or alias.name.startswith(SDK + "."):
                    bound[alias.asname or SDK] = alias.name if alias.asname else SDK
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module == SDK or node.module.startswith(SDK + "."):
                for alias in node.names:
                    bound[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return bound


def _path(node: ast.expr, bound: dict[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return bound.get(node.id)
    if isinstance(node, ast.Attribute):
        base = _path(node.value, bound)
        return None if base is None else f"{base}.{node.attr}"
    return None


def _is_harness(module: str) -> bool:
    return module == HARNESS or module.startswith(HARNESS + ".")


def _is_sdk_capability(path: str) -> bool:
    """Whether the dotted `path` is `pydantic_ai.capabilities` (or inside it) or a capability name the
    package root re-exports."""
    parts = path.split(".")
    return len(parts) >= 2 and parts[0] == SDK and parts[1] in SDK_CAPABILITY_NAMES


def reaches_capability_code(tree: ast.AST, *, sdk_capabilities: bool) -> list[tuple[int, str]]:
    """(line, what) for each place `tree` reaches the Harness, and with `sdk_capabilities` the SDK's capability
    code too, in any statement form, a literal dynamic import or an attribute of an imported `pydantic_ai`."""
    found: list[tuple[int, str]] = []
    bound = _bound_names(tree)

    def reaches(module: str) -> bool:
        return _is_harness(module) or (sdk_capabilities and _is_sdk_capability(module))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [(node.lineno, f"import of '{a.name}'") for a in node.names if reaches(a.name)]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names = [alias.name for alias in node.names]
            if reaches(node.module):
                found.append((node.lineno, f"from-import of '{node.module}' ({', '.join(names)})"))
            elif sdk_capabilities and node.module == SDK:
                found += [
                    (node.lineno, f"from-import of '{SDK}.{name}'") for name in names if name in SDK_CAPABILITY_NAMES
                ]
        elif isinstance(node, ast.Attribute) and sdk_capabilities:
            path = _path(node, bound)
            parent = _path(node.value, bound)
            if path is not None and _is_sdk_capability(path) and not (parent is not None and _is_sdk_capability(parent)):
                found.append((node.lineno, f"use of '{path}'"))
        elif isinstance(node, ast.Call):
            target = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
            if target in _DYNAMIC_IMPORTS and node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str) and reaches(first.value):
                    found.append((node.lineno, f"dynamic import of '{first.value}'"))
    return sorted(found)


def role_of(relpath: str) -> str:
    """`descriptor`, `adapter` or `other` for a path under the repo, by the layout of spec 04 R1:
    `agentogami/capabilities/<id>/descriptor.py` and `.../adapter.py` (a package of that name too)."""
    parts = relpath.split("/")
    if len(parts) >= 4 and parts[:2] == ["agentogami", "capabilities"]:
        stem = parts[3].removesuffix(".py")
        if stem == "descriptor":
            return "descriptor"
        if stem == "adapter":
            return "adapter"
    return "other"


def capability_code_offenders(package: Path) -> list[str]:
    """`path:line: what` for each module of *package* (the `agentogami` folder) that reaches code it must not: a
    descriptor, the Harness or the SDK's capability code; any file but an adapter, the Harness."""
    root = package.parent
    lines: list[str] = []
    for path in sorted(package.rglob("*.py")):
        relpath = path.relative_to(root).as_posix()
        role = role_of(relpath)
        if role == "adapter":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=relpath)
        lines += [f"{relpath}:{line}: {what}" for line, what in reaches_capability_code(tree, sdk_capabilities=role == "descriptor")]
    return lines


def test_only_adapters_reach_the_harness_and_descriptors_reach_no_sdk_capability_code() -> None:
    assert capability_code_offenders(PACKAGE) == []
    assert sum(1 for _ in PACKAGE.rglob("*.py")) > 100, "the scan read nothing"


@pytest.mark.parametrize(
    ("relpath", "role"),
    [
        ("agentogami/capabilities/retrieval/descriptor.py", "descriptor"),
        ("agentogami/capabilities/retrieval/adapter.py", "adapter"),
        ("agentogami/capabilities/retrieval/descriptor/__init__.py", "descriptor"),
        ("agentogami/capabilities/retrieval/adapter/inner.py", "adapter"),
        ("agentogami/capabilities/retrieval/helpers.py", "other"),
        ("agentogami/capabilities/catalog.py", "other"),
        ("agentogami/capabilities/descriptor.py", "other"),
        ("agentogami/testing/fakes/capability_alpha.py", "other"),
        ("agentogami/kernel/compose/capabilities.py", "other"),
    ],
)
def test_a_files_role_follows_the_layout(relpath: str, role: str) -> None:
    assert role_of(relpath) == role


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("import pydantic_ai_harness\n", id="import-harness"),
        pytest.param("import pydantic_ai_harness.sub as h\n", id="import-harness-submodule"),
        pytest.param("from pydantic_ai_harness import Thing\n", id="from-harness"),
        pytest.param("from pydantic_ai_harness.sub import Thing\n", id="from-harness-submodule"),
        pytest.param("def f():\n    from pydantic_ai_harness import Thing\n", id="lazy-in-a-function"),
        pytest.param("import importlib\nimportlib.import_module('pydantic_ai_harness.sub')\n", id="dynamic"),
        pytest.param("x = __import__('pydantic_ai_harness')\n", id="dunder-import"),
    ],
)
def test_the_harness_is_found_in_any_form(source: str) -> None:
    """In a descriptor and in any file outside an adapter alike."""
    assert len(reaches_capability_code(ast.parse(source), sdk_capabilities=True)) == 1, source
    assert len(reaches_capability_code(ast.parse(source), sdk_capabilities=False)) == 1, source


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("import pydantic_ai.capabilities\n", id="import"),
        pytest.param("import pydantic_ai.capabilities.hooks as h\n", id="submodule-aliased"),
        pytest.param("from pydantic_ai.capabilities import Hooks\n", id="from"),
        pytest.param("from pydantic_ai.capabilities.hooks import Hooks\n", id="from-submodule"),
        pytest.param("from pydantic_ai import capabilities\n", id="the-package-by-name"),
        pytest.param("from pydantic_ai import Agent, AgentCapability\n", id="a-reexported-name"),
        pytest.param("from pydantic_ai import CapabilityFunc as F\n", id="a-reexported-name-aliased"),
        pytest.param("import importlib\nimportlib.import_module('pydantic_ai.capabilities')\n", id="dynamic"),
        pytest.param("import pydantic_ai\nbase = pydantic_ai.capabilities.AbstractCapability\n", id="attribute"),
        pytest.param("import pydantic_ai as ai\nbase = ai.AgentCapability\n", id="attribute-through-an-alias"),
        pytest.param("from pydantic_ai import capabilities as c\nhooks = c.Hooks()\n", id="attribute-after-from"),
    ],
)
def test_sdk_capability_code_is_found_in_a_descriptor_and_only_there(source: str) -> None:
    assert len(reaches_capability_code(ast.parse(source), sdk_capabilities=True)) >= 1, source
    assert reaches_capability_code(ast.parse(source), sdk_capabilities=False) == [], "other files may use it"


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("from pydantic import BaseModel\nfrom agentogami.contracts import CapabilityParts\n", id="the-contracts"),
        pytest.param("from pydantic_ai.toolsets import FunctionToolset\n", id="an-sdk-toolset"),
        pytest.param("from pydantic_ai import Agent, RunContext\n", id="the-sdk-root"),
        pytest.param("import pydantic_ai\nagent = pydantic_ai.Agent\n", id="an-sdk-attribute"),
        pytest.param("from pydantic_ai.messages import ModelRequest\n", id="sdk-messages"),
        pytest.param("import importlib\nimportlib.import_module(name)\n", id="a-computed-target"),
        pytest.param("harness = 'pydantic_ai_harness'\n", id="the-name-as-text"),
    ],
)
def test_the_scan_leaves_alone_what_a_descriptor_may_import(source: str) -> None:
    assert reaches_capability_code(ast.parse(source), sdk_capabilities=True) == []


def test_a_planted_descriptor_and_a_planted_stray_fail_the_scan(tmp_path: Path) -> None:
    """On a copy of the real package: a descriptor that imports SDK capability code, a module outside an
    adapter that imports the Harness by a literal dynamic import (import-linter cannot see it), and an adapter
    that does both (allowed)."""
    shutil.copytree(PACKAGE, tmp_path / "agentogami", ignore=shutil.ignore_patterns("__pycache__"))
    capabilities = tmp_path / "agentogami" / "capabilities" / "planted"
    capabilities.mkdir(parents=True)
    (capabilities / "__init__.py").write_text("", encoding="utf-8")
    (capabilities / "descriptor.py").write_text("from pydantic_ai.capabilities import Hooks\n", encoding="utf-8")
    (capabilities / "adapter.py").write_text(
        "import pydantic_ai_harness\nfrom pydantic_ai.capabilities import Hooks\n", encoding="utf-8"
    )
    (tmp_path / "agentogami" / "kernel" / "planted_dynamic.py").write_text(
        "import importlib\nimportlib.import_module('pydantic_ai_harness')\n", encoding="utf-8"
    )
    assert capability_code_offenders(tmp_path / "agentogami") == [
        "agentogami/capabilities/planted/descriptor.py:1: from-import of 'pydantic_ai.capabilities' (Hooks)",
        "agentogami/kernel/planted_dynamic.py:2: dynamic import of 'pydantic_ai_harness'",
    ]
