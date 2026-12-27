"""05.48/05.49 client boundary: the brain package imports only `agentogami.api`, and the core names no client (R5).

05.48 bounded the product's imports of the core by an exact, shrinking list (97 edges at 06454ab4, 16 at 9f3097d6).
05.49 moved the product into its own package (`clients/brain/src/brain`) and re-pointed the last 16 edges through
`agentogami.api`, so the count is 0: `clients/brain/.importlinter` keeps the contract `product-imports-only-api` with no
exemption beyond the client rule that a client's `tests` subpackage may use `agentogami.testing`, and this file
fails on any import outside it, on a new exemption row, and on a core module the contract no longer covers.
`tests/fixtures/client_import_origin.txt` stays as the frozen evidence of the original 97 edges.
"""

from __future__ import annotations

import ast
import configparser
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

import grimp
import pytest

REPO = Path(__file__).resolve().parents[1]
BRAIN_SRC = REPO / "clients" / "brain" / "src"
BRAIN_CONFIG = REPO / "clients" / "brain" / ".importlinter"
CONTRACT = "importlinter:contract:product-imports-only-api"
# The one rule the contract keeps: a client's `tests` subpackage may use `agentogami.testing` (kernel/compose/scan.py).
CLIENT_TESTS_RULE = "brain.tests.** -> agentogami.testing.**"
# The original inventory is frozen evidence (06454ab4, 97 edges): hash it, never regenerate it.
_CANONICAL_ORIGIN_SHA256 = "523195dced29847000de77cba306f277b81894a4b9b7f2b2e358e54deebe3199"




# Historical 05.30 debt, NOT an R5 waiver: 05.73-75 must move these two
# product-specific readers and remove their rows together. Pin the full AST
# (signature/body, excluding locations) so neither behavior nor scope can grow.
# Existing host-to-product adapter names remain outside the definition rule;
# their client comparisons are still scanned, like the rest of shared core.
_HISTORICAL_CLIENT_DEFINITIONS = {
    ("agentogami/kernel/runtime/workspace_reads.py", "fresh_brain_mode"):
        "c4e6bc0acbd3a232ce2f051dcbf7380736880a331a67bdceb87e1b5292f9e2aa",
    ("agentogami/kernel/runtime/workspace_reads.py", "require_brain_run"):
        "89be24e9a141538e22315a4f149ef12b21f931e8859ab104bd5c5b55a3486fa3",
}
_HISTORICAL_CLIENT_BODIES = {
    ("agentogami/kernel/runtime/workspace_reads.py", "fresh_brain_mode"):
        "dae7a408bea5318b29b24a8db26625fb97c693814d2ce0489132de07b6676059",
    ("agentogami/kernel/runtime/workspace_reads.py", "require_brain_run"):
        "387a3c78f7859114c64b8253286eaff7ee690f82d84bc5e576741773855b8dc1",
}
# Re-audited 2026-10-17 (owner-approved): require_brain_run changed only by S5's generic
# `require_not_erased` receipt check (56d4a101); fresh_brain_mode unchanged (its old ast.dump pins still
# matched). Pins now hash a Python-version-stable dump (same normalizer as
# tests/kernel/state/single_writer_scan.py) so CI on 3.10-3.13 and 3.14 agrees.
_UNSTABLE_FIELDS = frozenset({"type_params", "type_comment"})


def stable_ast_dump(node: ast.AST) -> str:
    """A Python-version-stable dump of an AST, for the digest pins (CI runs 3.10 to 3.13).

    `ast.dump` changes between versions: 3.12 adds empty `type_params`, 3.13 omits empty fields, and a
    later release adds fields. This keeps only node type and its fields, skips `None` and empty
    list values and the version-specific fields above, and renders a constant by its repr. Positions
    and formatting are never included. Two parses of the same code give the same dump on any version.
    """
    if isinstance(node, ast.Constant):
        return f"Constant({node.value!r})"
    if isinstance(node, ast.AST):
        parts = []
        for name in node._fields:
            if name in _UNSTABLE_FIELDS:
                continue
            value = getattr(node, name, None)
            if value is None or (isinstance(value, list) and not value):
                continue
            parts.append(f"{name}={stable_ast_dump(value)}")
        return f"{type(node).__name__}({','.join(parts)})"
    if isinstance(node, list):
        return "[" + ",".join(stable_ast_dump(item) for item in node) + "]"
    return repr(node)

def _counted(source: str, target: str) -> bool:
    """An import the contract counts: a brain module reaching the core other than through `agentogami.api`."""
    if target != "agentogami" and not target.startswith("agentogami."):
        return False
    if target == "agentogami.api":
        return False
    if source == "brain.tests" or source.startswith("brain.tests."):
        return not (target == "agentogami.testing" or target.startswith("agentogami.testing."))
    return True


def _product(module: str) -> bool:
    return module == "brain" or module.startswith("brain.")


def _exemptions(path: Path) -> set[str] | None:
    config = configparser.ConfigParser(interpolation=None)
    config.read_string(path.read_text(encoding="ascii"))
    if CONTRACT not in config:
        return None
    lines = config[CONTRACT].get("ignore_imports", "").strip().splitlines()
    return {line.strip() for line in lines if line.strip()}


def _live_edges() -> set[tuple[str, str]]:
    graph = grimp.build_graph("brain", "agentogami", cache_dir=None)
    return {
        (source, target)
        for source in graph.modules if _product(source)
        for target in graph.find_modules_directly_imported_by(source)
        if _counted(source, target)
    }


def _client_selector(node: ast.AST) -> bool:
    selectors = {"client", "client_id", "client_name"}
    if isinstance(node, ast.Name):
        return node.id in selectors
    if isinstance(node, ast.Attribute):
        return node.attr in selectors or (
            node.attr in {"id", "name"} and isinstance(node.value, ast.Name) and node.value.id == "client"
        )
    return (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant)
            and node.slice.value in selectors)


def _client_literal(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and bool(node.value)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return any(_client_literal(value) for value in node.elts)
    if isinstance(node, ast.MatchValue):
        return _client_literal(node.value)
    if isinstance(node, ast.MatchOr):
        return any(_client_literal(pattern) for pattern in node.patterns)
    return False


def _core_findings() -> list[str]:
    # Ported from openclaw@c074824a27c96d3983043f9eeb33823cd1772d8c
    # scripts/lib/extension-import-boundary-checker.mts:createExtensionImportBoundaryChecker
    # (with changes): scoped source inventory and path/line diagnostics; Python AST,
    # no parser framework, caching or JS import resolution. R5 is a behavior rule,
    # not a ban on profile/capability/tool strings or explanatory prose.
    findings = []
    historical_seen = set()
    for path in sorted((REPO / "agentogami").rglob("*.py")):
        rel = path.relative_to(REPO).as_posix()
        if rel.startswith("agentogami/testing/"):
            continue
        definitions = rel.startswith("agentogami/kernel/") or rel in {"agentogami/contracts.py", "agentogami/api.py"}
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        top_level = {id(node) for node in tree.body}
        for node in ast.walk(tree):
            if definitions and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                body = ast.Module(body=node.body, type_ignores=[])
                digest = hashlib.sha256(stable_ast_dump(body).encode("utf-8")).hexdigest()
                if digest in _HISTORICAL_CLIENT_BODIES.values() and (
                    id(node) not in top_level or _HISTORICAL_CLIENT_BODIES.get((rel, node.name)) != digest
                ):
                    findings.append(f"{rel}:{node.lineno}: Historical client body clone {node.name}")
            if isinstance(node, ast.Compare):
                values = [node.left, *node.comparators]
                if any(_client_selector(value) for value in values) and any(_client_literal(value) for value in values):
                    findings.append(f"{rel}:{node.lineno}: client-specific comparison")
            elif isinstance(node, ast.Match) and _client_selector(node.subject):
                if any(_client_literal(case.pattern) for case in node.cases):
                    findings.append(f"{rel}:{node.lineno}: client-specific match")
            if definitions:
                name = None
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    name = node.name
                elif isinstance(node, ast.arg):
                    name = node.arg
                elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    name = node.id
                elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
                    name = node.attr
                # brain is the concrete client named by 05.49, not a profile name.
                if name and "brain" in re.sub(r"([a-z])([A-Z])", r"\1_\2", name).lower().split("_"):
                    key = (rel, name)
                    if (isinstance(node, ast.AsyncFunctionDef) and id(node) in top_level
                            and key in _HISTORICAL_CLIENT_DEFINITIONS):
                        if key in historical_seen:
                            findings.append(f"{rel}:{node.lineno}: Duplicate historical client definition {name}")
                        historical_seen.add(key)
                        digest = hashlib.sha256(stable_ast_dump(node).encode("utf-8")).hexdigest()
                        if digest != _HISTORICAL_CLIENT_DEFINITIONS[key]:
                            findings.append(f"{rel}:{node.lineno}: Changed historical client definition {name}")
                        continue
                    findings.append(f"{rel}:{node.lineno}: client-specific definition {name}")
    for rel, name in sorted(set(_HISTORICAL_CLIENT_DEFINITIONS) - historical_seen):
        findings.append(f"{rel}: Stale historical client definition {name}; remove the baseline row")
    return findings


BRAIN_IMPORTS = REPO / "tests/fixtures/core_imports_brain.txt"


def _import_sites(tree: ast.AST) -> tuple[list[str], list[str]]:
    """(import-time, inside-a-function) dotted names a module imports; the body of `if TYPE_CHECKING:` is not an import."""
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


def _brain_import_findings(root: Path) -> list[str]:
    """R5 for imports: a core module imports the brain package only if tests/fixtures/core_imports_brain.txt records it,
    with its kind (`adapter`: at import time; `lazy`: inside a function) and a reason. The record only shrinks."""
    recorded = {}
    for line in (root / "tests/fixtures/core_imports_brain.txt").read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            path, kind, reason = (part.strip() for part in line.split("|", 2))
            recorded[path] = (kind, reason)
    findings = [f"{path}: row has no reason" for path, (_, reason) in recorded.items() if not reason]
    seen = set()
    for path in sorted((root / "agentogami").rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        top, lazy = _import_sites(ast.parse(path.read_text(encoding="utf-8"), filename=rel))
        names = [name for name in (*top, *lazy) if name == "brain" or name.startswith("brain.")]
        if not names:
            continue
        seen.add(rel)
        kind = "adapter" if any(name == "brain" or name.startswith("brain.") for name in top) else "lazy"
        if rel not in recorded:
            findings.append(f"{rel}: imports the brain package ({kind}) and is not recorded: reach a client's services through "
                            "agentogami.hosts.services, or record the adapter with its reason")
        elif recorded[rel][0] != kind:
            findings.append(f"{rel}: recorded as {recorded[rel][0]} but it imports the brain package as {kind}")
    findings += [f"{rel}: recorded but it no longer imports the brain package: delete the row" for rel in sorted(set(recorded) - seen)]
    return findings


def test_core_never_names_a_client() -> None:
    """T05.48b: R5 core comparisons, client-specific kernel/API definitions, and an import of the brain package."""
    findings = [*_core_findings(), *_brain_import_findings(REPO)]
    assert not findings, "Client-specific core code: " + repr(findings)


@pytest.fixture
def boundary_copy():
    """Plants run only below a temp root, never in the lane: a copy of the core, the brain package and the contracts."""
    parent = Path(tempfile.gettempdir()) / "b0549"
    parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as folder:
        root = Path(folder)
        assert root.resolve().is_relative_to(parent.resolve())
        ignore = shutil.ignore_patterns("__pycache__")
        shutil.copytree(REPO / "agentogami", root / "agentogami", ignore=ignore)
        shutil.copytree(BRAIN_SRC, root / "clients" / "brain" / "src", ignore=ignore)
        shutil.copyfile(BRAIN_CONFIG, root / "clients" / "brain" / ".importlinter")
        (root / "tests/fixtures").mkdir(parents=True)
        shutil.copyfile(BRAIN_IMPORTS, root / "tests/fixtures/core_imports_brain.txt")
        shutil.copyfile(Path(__file__), root / "tests/test_client_boundary.py")
        yield root


def _copied_check(root: Path, name: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(root), str(root / "clients/brain/src"), env.get("PYTHONPATH", "")])
    script = (
        "from pathlib import Path; import agentogami, brain, runpy; "
        "assert Path(agentogami.__file__).resolve() == Path('agentogami/__init__.py').resolve(), agentogami.__file__; "
        "assert Path(brain.__file__).resolve() == Path('clients/brain/src/brain/__init__.py').resolve(), brain.__file__; "
        "checks=runpy.run_path('tests/test_client_boundary.py'); "
        f"checks[{name!r}]()"
    )
    return subprocess.run([sys.executable, "-c", script], cwd=root, env=env,
                          capture_output=True, text=True, timeout=120)


def test_core_client_branch_tripwire_rejects_planted_brain(boundary_copy: Path) -> None:
    (boundary_copy / "agentogami/kernel/boundary_plant.py").write_text(
        'def planted(client):\n    if client == "brain":\n        return True\n', encoding="utf-8")
    result = _copied_check(boundary_copy, "test_core_never_names_a_client")
    assert result.returncode != 0, "Planted client == brain passed the core check"
    assert "boundary_plant.py:2" in result.stderr, result.stderr


def test_product_import_count_never_grows() -> None:
    """T05.48a: the brain package's imports of the core outside `agentogami.api` are 0 and stay 0 (05.49)."""
    allowed = _exemptions(BRAIN_CONFIG)
    assert allowed is not None, "Missing product-imports-only-api import-linter contract"
    assert allowed == {CLIENT_TESTS_RULE}, "New product import exemptions: " + repr(sorted(allowed - {CLIENT_TESTS_RULE}))
    live = _live_edges()
    assert not live, "New product imports outside agentogami.api: " + repr(sorted(live))


def test_the_original_inventory_is_still_the_frozen_evidence() -> None:
    origin = {
        tuple(line.split(" -> "))
        for line in (REPO / "tests/fixtures/client_import_origin.txt").read_text(encoding="ascii").splitlines()
        if line and not line.startswith("#")
    }
    canonical = "\n".join(sorted(f"{source} -> {target}" for source, target in origin))
    assert len(origin) == 97 and hashlib.sha256(canonical.encode("ascii")).hexdigest() == _CANONICAL_ORIGIN_SHA256, (
        "Canonical product import origin changed"
    )


def test_product_boundary_covers_every_core_module() -> None:
    """A newly added core root cannot escape the contract: every child of `agentogami` but the api is forbidden."""
    config = configparser.ConfigParser(interpolation=None)
    config.read(BRAIN_CONFIG, encoding="ascii")
    rule = config[CONTRACT]
    assert set(rule["source_modules"].split()) == {"brain", "brain.**"}
    assert rule["as_packages"] == "False"
    assert rule["allow_indirect_imports"] == "True"
    assert rule["unmatched_ignore_imports_alerting"] == "error"
    graph = grimp.build_graph("agentogami", cache_dir=None)
    roots = {module for module in graph.modules if module.count(".") == 1 and module != "agentogami.api"}
    assert set(rule["forbidden_modules"].split()) == {"agentogami", *roots, *(root + ".**" for root in roots)}


def _lint_product(root: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(root), str(root / "clients/brain/src"), env.get("PYTHONPATH", "")])
    script = (
        "from pathlib import Path; import agentogami, brain; "
        "assert Path(agentogami.__file__).resolve() == Path('agentogami/__init__.py').resolve(), agentogami.__file__; "
        "assert Path(brain.__file__).resolve() == Path('clients/brain/src/brain/__init__.py').resolve(), brain.__file__; "
        "from importlinter.cli import lint_imports_command; lint_imports_command()"
    )
    return subprocess.run(
        [sys.executable, "-c", script, "--config", str(root / "clients/brain/.importlinter"),
         "--contract", "product-imports-only-api", "--no-cache"],
        cwd=root, env=env, capture_output=True, text=True, timeout=120)


@pytest.mark.parametrize("source", [
    "import agentogami.check_reports\n",
    "def lazy():\n    import agentogami.check_reports\n",
    "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from agentogami import check_reports\n",
    "from agentogami.kernel.compose import validate\n",
])
def test_product_new_edge_rejected_by_graph_and_importlinter(boundary_copy: Path, source: str) -> None:
    (boundary_copy / "clients/brain/src/brain/boundary_plant.py").write_text(source, encoding="utf-8")
    result = _copied_check(boundary_copy, "test_product_import_count_never_grows")
    assert result.returncode != 0, "A new core edge outside agentogami.api passed"
    assert "New product imports outside agentogami.api" in result.stderr, result.stderr
    assert "brain.boundary_plant" in result.stderr, result.stderr
    lint = _lint_product(boundary_copy)
    assert lint.returncode != 0, lint.stdout + lint.stderr
    assert "BROKEN" in lint.stdout and "brain.boundary_plant" in lint.stdout, lint.stdout + lint.stderr


def test_product_new_exemption_is_rejected(boundary_copy: Path) -> None:
    (boundary_copy / "clients/brain/src/brain/boundary_plant.py").write_text("import agentogami.check_reports\n", encoding="utf-8")
    config = boundary_copy / "clients/brain/.importlinter"
    source = config.read_bytes().decode("ascii")
    with config.open("w", encoding="ascii", newline="") as stream:
        stream.write(source + "\n    brain.boundary_plant -> agentogami.check_reports\n")
    result = _copied_check(boundary_copy, "test_product_import_count_never_grows")
    assert result.returncode != 0, "A new exemption row was accepted"
    assert "New product import exemptions" in result.stderr, result.stderr


def test_product_api_and_package_relative_imports_remain_allowed(boundary_copy: Path) -> None:
    (boundary_copy / "clients/brain/src/brain/boundary_plant.py").write_text(
        "from agentogami.api import AgentSpec\nfrom . import records\n", encoding="utf-8")
    result = _copied_check(boundary_copy, "test_product_import_count_never_grows")
    assert result.returncode == 0, result.stderr
    lint = _lint_product(boundary_copy)
    assert lint.returncode == 0, lint.stdout + lint.stderr


def test_the_client_tests_package_may_use_the_test_kit_but_nothing_else(boundary_copy: Path) -> None:
    plant = boundary_copy / "clients/brain/src/brain/tests/boundary_plant.py"
    plant.write_text("from agentogami.testing.fakes.connector import ResponseLost\n", encoding="utf-8")
    assert _copied_check(boundary_copy, "test_product_import_count_never_grows").returncode == 0
    assert _lint_product(boundary_copy).returncode == 0
    plant.write_text("from agentogami.kernel.compose import validate\n", encoding="utf-8")
    result = _copied_check(boundary_copy, "test_product_import_count_never_grows")
    assert result.returncode != 0 and "brain.tests.boundary_plant" in result.stderr, result.stderr
    assert _lint_product(boundary_copy).returncode != 0




@pytest.mark.parametrize("source", [
    'def planted(client_id):\n    return "acme" == client_id\n',
    'def planted(principal):\n    return principal.client_id in ("brain", "acme")\n',
    'def planted(client):\n    return client.name != "brain"\n',
    'def planted(client):\n    match client:\n        case "brain":\n            return True\n',
    'class BrainOptions:\n    pass\n',
    'class Options:\n    brain_mode: str\n',
])
def test_core_client_specific_constructs_rejected(boundary_copy: Path, source: str) -> None:
    (boundary_copy / "agentogami/kernel/boundary_plant.py").write_text(source, encoding="utf-8")
    result = _copied_check(boundary_copy, "test_core_never_names_a_client")
    assert result.returncode != 0, "Client-specific core construct passed"
    assert "boundary_plant.py:" in result.stderr, result.stderr


def test_core_generic_tenancy_profiles_capabilities_and_tools_stay_allowed(boundary_copy: Path) -> None:
    (boundary_copy / "agentogami/kernel/boundary_plant.py").write_text(
        'def generic(client_id, principal, row, profile, capability):\n'
        '    """Never if client == brain. Prose is not behavior."""\n'
        '    if client_id == principal.client_id and row["client_id"] == client_id:\n'
        '        return profile == "research", capability == "brain", "brain.build_agent"\n',
        encoding="utf-8")
    result = _copied_check(boundary_copy, "test_core_never_names_a_client")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("change", ["modified", "removed", "duplicated", "nested"])
def test_core_historical_client_definition_cannot_change_or_go_stale(boundary_copy: Path, change: str) -> None:
    path = boundary_copy / "agentogami/kernel/runtime/workspace_reads.py"
    source = path.read_bytes().decode("utf-8")
    node = next(node for node in ast.walk(ast.parse(source))
                if isinstance(node, ast.AsyncFunctionDef) and node.name == "fresh_brain_mode")
    lines = source.splitlines(keepends=True)
    if change == "modified":
        lines.insert(node.lineno, "    return None\n")
    elif change == "removed":
        del lines[node.lineno - 1:node.end_lineno]
    elif change == "duplicated":
        lines.extend(lines[node.lineno - 1:node.end_lineno])
    else:
        del lines[node.lineno - 1:node.end_lineno]
        nested = ast.ClassDef(name="Generic", bases=[], keywords=[], body=[node], decorator_list=[])
        nested_source = ast.unparse(ast.fix_missing_locations(nested))
        assert ast.dump(ast.parse(nested_source).body[0].body[0]) == ast.dump(node)
        lines.append("\n" + nested_source + "\n")
    with path.open("w", encoding="utf-8", newline="") as stream:
        stream.write("".join(lines))
    result = _copied_check(boundary_copy, "test_core_never_names_a_client")
    assert result.returncode != 0, "Historical core client definition changed without retirement review"
    expected = {"modified": "Changed historical", "removed": "Stale historical",
                "duplicated": "Duplicate historical", "nested": "Stale historical"}
    assert expected[change] in result.stderr, result.stderr


def test_review_f3_renamed_historical_body_clone_is_rejected(boundary_copy: Path) -> None:
    path = boundary_copy / "agentogami/kernel/runtime/workspace_reads.py"
    source = path.read_bytes().decode("utf-8")
    node = next(node for node in ast.walk(ast.parse(source))
                if isinstance(node, ast.AsyncFunctionDef) and node.name == "fresh_brain_mode")
    lines = source.splitlines(keepends=True)
    copied = "".join(lines[node.lineno - 1:node.end_lineno]).replace(
        "async def fresh_brain_mode(", "async def fresh_workspace_mode(", 1)
    with path.open("w", encoding="utf-8", newline="") as stream:
        stream.write(source + "\n" + copied)
    result = _copied_check(boundary_copy, "test_core_never_names_a_client")
    assert result.returncode != 0, "F3: renamed copy of historical client body passed"
    assert "Historical client body clone" in result.stderr, result.stderr


@pytest.mark.parametrize("source", [
    "from brain.ext.workspace import WorkspaceStore\n",
    "import brain\n",
    "def lazy():\n    from brain import records\n",
])
def test_core_import_of_the_brain_package_is_rejected_unless_recorded(boundary_copy: Path, source: str) -> None:
    (boundary_copy / "agentogami/kernel/boundary_plant.py").write_text(source, encoding="utf-8")
    result = _copied_check(boundary_copy, "test_core_never_names_a_client")
    assert result.returncode != 0, "A core import of the brain package passed"
    assert "boundary_plant.py" in result.stderr and "not recorded" in result.stderr, result.stderr


def test_a_recorded_row_without_its_import_is_stale(boundary_copy: Path) -> None:
    path = boundary_copy / "agentogami/hosts/brain_lessons.py"
    path.write_text("\"\"\"emptied\"\"\"\n", encoding="utf-8")
    result = _copied_check(boundary_copy, "test_core_never_names_a_client")
    assert result.returncode != 0 and "brain_lessons.py: recorded but it no longer imports" in result.stderr, result.stderr


def test_no_module_a_live_agent_loads_needs_the_brain_package() -> None:
    """A live agent's app has no brain package, so one import of it, through any number of modules, and no agent starts.
    `test_served_host_modules.py` starts that app, but only when a change leads the selection to it; this reads the source and is
    in every pull request's run. An import inside a function is allowed: it runs only where the package is."""
    from tests.clients.brain.test_clean_core_0549 import adapter_chains

    listed = (REPO / "tests" / "fixtures" / "served_host_modules.txt").read_text(encoding="utf-8").splitlines()
    # memory imports the file store's error in a `try` and loads without it (tests/hosts/test_memory_without_brain.py)
    chains = adapter_chains(loads_without=frozenset({"agentogami.hosts.memory"}))
    served = [name for line in listed if (name := line.split("#", 1)[0].strip())]
    assert len(served) > 50 and "agentogami.hosts.build_approval" in chains, "both sides of the comparison are read"
    needing = [chains[name] for name in served if name in chains]
    assert not needing, "a live agent would not start; these modules it loads import the brain package:\n" + "\n".join(needing)


def test_the_recorded_imports_have_a_reason_and_a_kind() -> None:
    rows = [line for line in BRAIN_IMPORTS.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]
    assert rows
    for row in rows:
        path, kind, reason = (part.strip() for part in row.split("|", 2))
        assert path.startswith("agentogami/") and kind in {"adapter", "lazy"} and len(reason) > 20, row
