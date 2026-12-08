"""A ratchet on private names imported across component lines (the module review's finding F2, 2026-10-26).

A host, a capability or a kernel component that imports another component's underscore name (or a module whose path has
an underscore part) uses an internal the owner may change at any time: the owner's semver (contracts, `agentogami.api`)
does not cover it, so a refactor can break the importer silently. Today's imports are recorded in
tests/fixtures/private_imports.txt, one `importer -> module:name` per line. A new one fails this test: give the name a
public spelling in its owner (its `__init__` or the module), or, when that is wrong, add the line in a reviewed change.
A recorded import that is gone fails too, so the list stays exact and only shrinks.

A component is `agentogami.kernel.<part>`, `agentogami.capabilities.<name>`, `agentogami.adapters.<name>`, or another
top-level module or package of `agentogami` (`agentogami.hosts`, `agentogami.contracts`, ...). Imports inside a component, and
the test kit (`agentogami/testing`), are not counted. It sees `from agentogami.x import _y` statements only: a private
attribute reached through a public import (`kernel.composer._authority`) or `import agentogami.x._y` is not seen.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RECORDED = ROOT / "tests" / "fixtures" / "private_imports.txt"


def component(module: str) -> str:
    parts = module.split(".")
    if parts[0] != "agentogami" or len(parts) == 1:
        return parts[0]
    if parts[1] in ("kernel", "capabilities", "adapters") and len(parts) > 2:
        return ".".join(parts[:3])
    return ".".join(parts[:2])


def private(name: str) -> bool:
    return name.startswith("_") and not name.startswith("__")


def private_imports(package: Path = ROOT / "agentogami") -> list[str]:
    found: set[str] = set()
    for path in sorted(package.rglob("*.py")):
        relative = path.relative_to(package.parent).with_suffix("")
        parts = list(relative.parts)
        if "testing" in parts:
            continue
        if parts[-1] == "__init__":
            parts = parts[:-1]
        importer = ".".join(parts)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.ImportFrom) and node.level == 0 and node.module
                    and node.module.startswith("agentogami")):
                continue
            if component(node.module) == component(importer):
                continue
            hidden_module = any(private(part) for part in node.module.split("."))
            for alias in node.names:
                if hidden_module or private(alias.name):
                    found.add(f"{importer} -> {node.module}:{alias.name}")
    return sorted(found)


def recorded() -> list[str]:
    return [line for line in RECORDED.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]


def test_no_new_private_import_crosses_a_component_line() -> None:
    found, listed = private_imports(), recorded()
    new = [line for line in found if line not in listed]
    gone = [line for line in listed if line not in found]
    assert not new, ("a new private import across a component line (give the name a public spelling in its owner, "
                     f"or record it in a reviewed change): {new}")
    assert not gone, f"these recorded private imports are gone: remove them from {RECORDED.name}: {gone}"


def test_the_ratchet_sees_a_planted_private_import(tmp_path: Path) -> None:
    package = tmp_path / "agentogami"
    (package / "hosts").mkdir(parents=True)
    (package / "kernel" / "dispatch").mkdir(parents=True)
    (package / "hosts" / "x.py").write_text("from agentogami.kernel.dispatch.capability import _clean\n"
                                           "from agentogami.hosts.y import _same_component\n")
    (package / "kernel" / "dispatch" / "z.py").write_text("from agentogami.kernel.dispatch._inner import name\n"
                                                         "from agentogami.contracts import _leak\n")
    assert private_imports(package) == ["agentogami.hosts.x -> agentogami.kernel.dispatch.capability:_clean",
                                        "agentogami.kernel.dispatch.z -> agentogami.contracts:_leak"]


def test_the_no_test_kit_contract_covers_every_top_level_module() -> None:
    """Review M7: `production-imports-no-test-kit` names its sources; a new top-level module must join them."""
    import configparser

    config = configparser.ConfigParser()
    config.read(ROOT / ".importlinter")
    listed = set(config["importlinter:contract:production-imports-no-test-kit"]["source_modules"].split())
    package = ROOT / "agentogami"
    present = {f"agentogami.{p.stem}" for p in package.glob("*.py") if p.stem not in ("__init__", "_version")}
    present |= {f"agentogami.{p.name}" for p in package.iterdir() if (p / "__init__.py").exists() and p.name != "testing"}
    assert listed == present, f"add or remove in .importlinter: {sorted(present ^ listed)}"
