"""T01.09: the import rules of spec 01 section 4.6 hold (work item 01.09).

Work item 01.09; spec 01 section 4.1 ("imports only stdlib, `pydantic` and `typing_extensions`") and
section 4.6; design section 4.5 (the layers, "enforced by import-linter") and section 3.3 (no SDK type
reaches a contract). Two checks keep `agentogami/contracts.py` a leaf, and they cover each other's gaps:

* an AST allowlist (`test_contracts_import_allowlist`): every import in the file, the lazy ones inside
  functions, the `TYPE_CHECKING` ones and the relative ones included, names the standard library,
  `pydantic` or `typing_extensions`; and no `importlib.import_module` or `__import__` is used, which
  import-linter cannot see. It is exhaustive on the allowed side, so an unknown package fails too;
* the `contracts-is-leaf` rule in `.importlinter`: no `agentogami.*` module and none of the kernel's SDKs
  or I/O libraries, checked on grimp's import graph, which counts every import statement.

The kernel rules of design section 4.5 (the `layers` contract, and "only the gateway imports provider
clients") were written in `.importlinter` by work item 01.09 as a commented block, because import-linter
fails on a contract whose modules are missing. Work item 02.10 created `agentogami/kernel/` with an empty
package per layer and switched the block on. The tests here run its exact text on a synthetic kernel tree
(a clean tree passes; each planted upward, sibling or provider import breaks the right contract), check
that the block stays active, and run the whole file over the real tree, where every contract is kept.

Not covered here: the concrete model classes (`pydantic_ai.models.*`). import-linter squashes an
external package to its top-level name, so it can name `anthropic` but not `pydantic_ai.models`; the
gateway item of spec 02 adds an AST check for those, with this file's `_import_sites` as the pattern.

Ported from hermes-agent@0a374d167 scripts/ci/check_lazy_deps_imports.py:_import_sites and
_relative_target, with changes: an allowlist of roots instead of one forbidden module, every import
site is returned with its root (so the tests can tell that the scan saw something), a relative import is
always an offender, and `importlib.import_module` and `__import__` are caught (Hermes needs only the
statements). Hermes runs its checker as a script against fixture repos (`tests/pm/test_no_lazy_deps.py:
test_checker_outcomes`); the pattern kept here is the table of sources and the planted import that must
fail, run on a copy of the real tree.
"""

from __future__ import annotations

import ast
import configparser
import io
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest

REPO = Path(__file__).resolve().parents[2]
IMPORTLINTER = REPO / ".importlinter"
CONTRACTS = REPO / "agentogami" / "contracts.py"
CONTRACTS_RELPATH = "agentogami/contracts.py"

# Spec 01 section 4.1: "imports only stdlib, `pydantic` and `typing_extensions`".
ALLOWED_ROOTS = frozenset(sys.stdlib_module_names) | {"pydantic", "typing_extensions"}

# Spec 01 section 4.6, `contracts-is-leaf`: these must be refused. The config may refuse more.
SPEC_FORBIDDEN_SDKS = (
    "pydantic_ai", "pydantic_ai_harness", "pydantic_graph", "sqlalchemy", "httpx", "fastmcp", "mcp",
    "anthropic", "openai", "google",
)

# Design section 4.5 (and section 12.1's layout): the kernel components, top to bottom within the
# kernel. `hosts` sits above them and `contracts` below them, both outside `agentogami/kernel/`.
KERNEL_COMPONENTS = (
    "compose", "runtime", "gateway", "dispatch", "context", "policy", "budget", "events", "state",
)

# The console script's entry point, run with this interpreter (as tests/test_import_contracts.py does).
_ENTRY = "from importlinter.cli import lint_imports_command; lint_imports_command()"

# What import-linter cannot see: a module chosen at run time.
_DYNAMIC_IMPORTS = frozenset({"__import__", "import_module"})


# --- the AST scan -----------------------------------------------------------------------------


def _relative_target(relpath: str, node: ast.ImportFrom) -> str | None:
    # Ported from hermes-agent@0a374d167 scripts/ci/check_lazy_deps_imports.py:_relative_target
    # (the logic is unchanged).
    """The absolute module a relative from-import resolves to for the file at *relpath*."""
    parts = PurePosixPath(relpath).with_suffix("").parts[:-1]
    up = node.level - 1
    if up > len(parts):
        return None
    base = parts[: len(parts) - up] if up else parts
    mod = node.module.split(".") if node.module else []
    return ".".join([*base, *mod])


def _import_sites(tree: ast.AST, relpath: str) -> list[tuple[int, str, str]]:
    # Ported from hermes-agent@0a374d167 scripts/ci/check_lazy_deps_imports.py:_import_sites (with changes)
    """(line, root, description) for every import in *tree*, wherever it sits.

    `ast.walk` reaches the imports inside functions, classes, `try` blocks and `if TYPE_CHECKING:`. The
    root is the top-level package an import names (`pydantic_ai` for `from pydantic_ai.models import X`),
    `<relative>` for any relative import (the file lives in `agentogami`, so a relative import can only
    reach another agentogami module), and `<dynamic>` for every use of `__import__` or `import_module`
    (the target is a string, so only the use itself can be refused).
    """
    sites: list[tuple[int, str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                sites.append((node.lineno, alias.name.partition(".")[0], f"import of '{alias.name}'"))
        elif isinstance(node, ast.ImportFrom):
            names = ", ".join(a.name for a in node.names)
            if node.level == 0:
                module = node.module or ""
                sites.append((node.lineno, module.partition(".")[0], f"from-import of '{module}' ({names})"))
            else:
                resolved = _relative_target(relpath, node)
                dots = "." * node.level
                sites.append((
                    node.lineno,
                    "<relative>",
                    f"relative from-import of '{dots}{node.module or ''}' ({names}), resolves to '{resolved}'",
                ))
            for alias in node.names:
                if alias.name in _DYNAMIC_IMPORTS:
                    sites.append((node.lineno, "<dynamic>", f"import of the dynamic importer '{alias.name}'"))
        elif isinstance(node, ast.Name) and node.id in _DYNAMIC_IMPORTS:
            sites.append((node.lineno, "<dynamic>", f"use of '{node.id}'"))
        elif isinstance(node, ast.Attribute) and node.attr in _DYNAMIC_IMPORTS:
            sites.append((node.lineno, "<dynamic>", f"use of '.{node.attr}'"))
    return sorted(sites)


def _offenders(source: str, relpath: str = CONTRACTS_RELPATH) -> list[tuple[int, str]]:
    """(line, root) for each import in *source* that the allowlist does not name."""
    sites = _import_sites(ast.parse(source), relpath)
    return [(line, root) for line, root, _ in sites if root not in ALLOWED_ROOTS]


def _roots(source: str) -> set[str]:
    return {root for _, root, _ in _import_sites(ast.parse(source), CONTRACTS_RELPATH)}


def test_contracts_import_allowlist():
    """T01.09 (spec 01 section 4.1, 4.6): `agentogami/contracts.py` imports only the standard library,
    `pydantic` and `typing_extensions`, and never `importlib.import_module` or `__import__`. The scan
    never passes by scanning nothing: it must see the `pydantic` import the module is built on."""
    source = CONTRACTS.read_text(encoding="utf-8")
    sites = _import_sites(ast.parse(source, filename=str(CONTRACTS)), CONTRACTS_RELPATH)
    offenders = [f"{CONTRACTS_RELPATH}:{line}: {text}" for line, root, text in sites if root not in ALLOWED_ROOTS]
    assert offenders == [], "contracts must stay a leaf (spec 01 section 4.6):\n" + "\n".join(offenders)
    assert "pydantic" in {root for _, root, _ in sites}, "the scan saw no pydantic import: it read nothing"


BANNED = [
    # An SDK, in every statement form.
    pytest.param("import pydantic_ai\n", [(1, "pydantic_ai")], id="import-sdk"),
    pytest.param("import pydantic_ai.models.openai as m\n", [(1, "pydantic_ai")], id="import-sdk-submodule-aliased"),
    pytest.param("from pydantic_ai import Agent\n", [(1, "pydantic_ai")], id="from-sdk"),
    pytest.param("from pydantic_ai import (\n    Agent,\n    Tool,\n)\n", [(1, "pydantic_ai")], id="from-sdk-multiline"),
    pytest.param("import os, requests\n", [(1, "requests")], id="only-the-offending-alias"),
    pytest.param("from pydantic_core import PydanticCustomError\n", [(1, "pydantic_core")], id="not-pydantic-itself"),
    # An agentogami module, in every statement form (design section 4.5: contracts is the bottom layer).
    pytest.param("import agentogami\n", [(1, "agentogami")], id="import-agentogami"),
    pytest.param("import agentogami.types as t\n", [(1, "agentogami")], id="import-agentogami-module"),
    pytest.param("from agentogami import types\n", [(1, "agentogami")], id="from-agentogami-import-module"),
    pytest.param("from agentogami.types import Message\n", [(1, "agentogami")], id="from-agentogami-module"),
    # Relative imports: always an agentogami module.
    pytest.param("from . import types\n", [(1, "<relative>")], id="relative-bare"),
    pytest.param("from .types import Message\n", [(1, "<relative>")], id="relative-module"),
    pytest.param("from .. import types\n", [(1, "<relative>")], id="relative-parent"),
    pytest.param("from ..kernel.state import Repo\n", [(1, "<relative>")], id="relative-parent-module"),
    # Wherever the statement sits.
    pytest.param("def _lazy():\n    from agentogami import types\n", [(2, "agentogami")], id="lazy-in-function"),
    pytest.param(
        "class C:\n    def m(self):\n        import anthropic\n", [(3, "anthropic")], id="lazy-in-method"
    ),
    pytest.param(
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from agentogami.types import Message\n",
        [(3, "agentogami")],
        id="type-checking-block",
    ),
    pytest.param("try:\n    import ujson\nexcept ImportError:\n    ujson = None\n", [(2, "ujson")], id="try-except-import"),
    # A module chosen at run time, which import-linter cannot see (review 01.02, M-4).
    pytest.param(
        "import importlib\nimportlib.import_module('agentogami.types')\n", [(2, "<dynamic>")], id="importlib-import_module"
    ),
    pytest.param(
        "import importlib as il\nil.import_module(name)\n", [(2, "<dynamic>")], id="importlib-aliased-module"
    ),
    pytest.param(
        "from importlib import import_module\nimport_module('x')\n",
        [(1, "<dynamic>"), (2, "<dynamic>")],
        id="import_module-imported-by-name",
    ),
    pytest.param(
        "from importlib import import_module as load\nload('x')\n", [(1, "<dynamic>")], id="import_module-aliased"
    ),
    pytest.param("__import__('os')\n", [(1, "<dynamic>")], id="dunder-import-call"),
    pytest.param("load = __import__\n", [(1, "<dynamic>")], id="dunder-import-reference"),
    pytest.param("import builtins\nbuiltins.__import__('x')\n", [(2, "<dynamic>")], id="builtins-dunder-import"),
    pytest.param(
        "def _later():\n    return __import__('anthropic')\n", [(2, "<dynamic>")], id="dunder-import-in-function"
    ),
]


@pytest.mark.parametrize(("source", "expected"), BANNED)
def test_the_allowlist_refuses_every_form_of_import(source, expected):
    """Hermes `test_checker_outcomes` (pattern): each planted source is refused, at its own line."""
    assert _offenders(source) == expected


ALLOWED = [
    pytest.param(
        "from __future__ import annotations\n"
        "import enum\n"
        "from collections.abc import Iterable\n"
        "from typing import Protocol, runtime_checkable\n"
        "from pydantic import BaseModel\n"
        "import pydantic.v1\n"
        "from typing_extensions import Self\n"
        "import importlib\n",
        {"__future__", "enum", "collections", "typing", "pydantic", "typing_extensions", "importlib"},
        id="stdlib-pydantic-typing_extensions",
    ),
    pytest.param(
        "# import pydantic_ai\n'''from agentogami import types'''\nx = 'import anthropic'\n"
        "y = 'importlib.import_module'\n",
        set(),
        id="comments-and-strings-are-not-imports",
    ),
    pytest.param(
        "import_modules = 1\nobj.import_modules()\nobj.__import__s\n", set(), id="similar-names-are-not-dynamic-imports"
    ),
]


@pytest.mark.parametrize(("source", "roots"), ALLOWED)
def test_the_allowlist_passes_what_the_spec_allows(source, roots):
    """The scan is not just strict: it sees these imports (their roots) and refuses none of them."""
    assert _offenders(source) == []
    assert _roots(source) == roots


# --- the import-linter side ---------------------------------------------------------------------


def _lint_imports(config: Path, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _ENTRY, "--config", str(config), "--no-cache"],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=300,
    )


def _flat(result: subprocess.CompletedProcess[str]) -> str:
    """The output on one line per run of whitespace: import-linter wraps a long contract name."""
    return " ".join(result.stdout.split())


def _copy_tree(dest: Path) -> Path:
    """A copy of the package and `.importlinter` in *dest*: the planted imports never touch the repo."""
    shutil.copytree(REPO / "agentogami", dest / "agentogami", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(IMPORTLINTER, dest / ".importlinter")
    return dest


@pytest.fixture(scope="module")
def real_tree_lint() -> subprocess.CompletedProcess[str]:
    """`lint-imports` once over the real tree and the real `.importlinter`, for the tests that read it."""
    return _lint_imports(IMPORTLINTER, REPO)


def test_the_leaf_rule_is_in_the_config_and_kept(real_tree_lint):
    """`contracts-is-leaf` is an active contract, and the real tree keeps it (T00.7 only checks the exit
    code, which would not notice a deleted contract)."""
    result = real_tree_lint
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"{_contract_name('contracts-is-leaf')} KEPT" in _flat(result), result.stdout


@pytest.mark.parametrize(
    ("planted", "offset", "root", "chain"),
    [
        pytest.param(
            "import pydantic_ai\n", 0, "pydantic_ai",
            "agentogami.contracts is not allowed to import pydantic_ai", id="sdk"),
        pytest.param(
            "def _lazy():\n    from agentogami import check_reports\n", 1, "agentogami",
            "agentogami.contracts is not allowed to import agentogami.check_reports", id="lazy-agentogami-import"),
    ],
)
def test_a_planted_import_fails_the_allowlist_and_lint_imports(tmp_path, planted, offset, root, chain):
    """T01.09 Done when: on a copy of the tree, a planted import breaks both checks. The AST check names
    the line and the root; `lint-imports` breaks `contracts-is-leaf` and prints the import."""
    tree = _copy_tree(tmp_path)
    contracts = tree / "agentogami" / "contracts.py"
    clean = contracts.read_text(encoding="utf-8").rstrip("\n")
    contracts.write_text(clean + "\n\n" + planted, encoding="utf-8")
    planted_line = len(clean.splitlines()) + 2 + offset  # one blank line, then the planted text

    assert _offenders(contracts.read_text(encoding="utf-8")) == [(planted_line, root)]

    result = _lint_imports(tree / ".importlinter", tree)
    assert result.returncode != 0, f"the planted import passed lint-imports:\n{result.stdout}"
    assert f"{_contract_name('contracts-is-leaf')} BROKEN" in _flat(result), result.stdout
    assert chain in _flat(result), result.stdout
    assert f"(l.{planted_line})" in _flat(result), result.stdout


def test_every_sdk_the_spec_names_is_refused(tmp_path):
    """Spec 01 section 4.6: pydantic_ai, pydantic_ai_harness, pydantic_graph, sqlalchemy, httpx, fastmcp,
    mcp and the provider SDKs each break `contracts-is-leaf`, installed or not. One planted file."""
    tree = _copy_tree(tmp_path)
    contracts = tree / "agentogami" / "contracts.py"
    imports = "\n".join(f"import {name}" for name in SPEC_FORBIDDEN_SDKS)
    contracts.write_text(contracts.read_text(encoding="utf-8") + "\n\n" + imports + "\n", encoding="utf-8")
    result = _lint_imports(tree / ".importlinter", tree)
    assert result.returncode != 0, result.stdout
    missing = [n for n in SPEC_FORBIDDEN_SDKS if f"agentogami.contracts is not allowed to import {n}:" not in _flat(result)]
    assert missing == [], f"not refused: {missing}\n{result.stdout}"
    # The AST allowlist refuses them too: none is the standard library, pydantic or typing_extensions.
    assert [n for n in SPEC_FORBIDDEN_SDKS if not _offenders(f"import {n}\n")] == []


# --- the kernel rules of design section 4.5, switched on by work item 02.10 ---------------------


def _config_text() -> str:
    return IMPORTLINTER.read_text(encoding="ascii")


def _commented_kernel_lines(text: str) -> list[str]:
    """Lines of the old inactive kernel block (01.09 wrote it with a `#|` prefix on every line)."""
    return [line for line in text.splitlines() if line.startswith("#|")]


def _contract(contract_id: str) -> configparser.SectionProxy:
    """An active contract of the real file."""
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(_config_text())
    return parser[f"importlinter:contract:{contract_id}"]


def _contract_name(contract_id: str) -> str:
    return _contract(contract_id)["name"]


def _sections(text: str, wanted: tuple[str, ...]) -> str:
    """The `[importlinter]` header and only the *wanted* contracts, as an INI file."""
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(text)
    out = configparser.ConfigParser(interpolation=None)
    out["importlinter"] = dict(parser["importlinter"])
    for contract_id in wanted:
        out[f"importlinter:contract:{contract_id}"] = dict(parser[f"importlinter:contract:{contract_id}"])
    buffer = io.StringIO()
    out.write(buffer)
    return buffer.getvalue()


KERNEL_RULES = ("kernel-layers", "provider-clients-only-in-gateway")


def _package(root: Path, relpath: str, body: str = "") -> None:
    path = root / "agentogami" / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    if body or not path.exists():
        path.write_text(body, encoding="utf-8")


def _kernel_skeleton(root: Path) -> None:
    """The empty packages the layers need: `hosts`, `kernel` and one package per component."""
    for relpath in ("hosts", "kernel", *(f"kernel/{c}" for c in KERNEL_COMPONENTS)):
        _package(root, f"{relpath}/__init__.py")


# Clean imports, each pointing down the layers (design section 4.5). `gateway` imports a provider SDK,
# the one place that may; `hosts` imports `gateway` and the SDK stays out of its own imports.
CLEAN_KERNEL = {
    "hosts/bootstrap.py": "import agentogami.kernel.compose\nimport agentogami.kernel.gateway\nimport agentogami.kernel.runtime\n",
    "kernel/compose/build.py": (
        "import agentogami.kernel.runtime\nimport agentogami.kernel.gateway\nimport agentogami.kernel.dispatch\n"
        "import agentogami.kernel.context\nimport agentogami.contracts\n"
    ),
    "kernel/runtime/loop.py": "import agentogami.kernel.policy\nimport agentogami.kernel.events\nimport agentogami.contracts\n",
    "kernel/gateway/model.py": (
        "import anthropic\nfrom google.genai import types\nimport openai\n"
        "import agentogami.kernel.budget\nimport agentogami.kernel.events\n"
    ),
    "kernel/dispatch/call.py": "import agentogami.kernel.policy\nimport agentogami.kernel.state\n",
    "kernel/context/fit.py": "import agentogami.kernel.budget\nimport agentogami.contracts\n",
    "kernel/policy/rules.py": "import agentogami.kernel.events\nimport agentogami.kernel.state\n",
    "kernel/budget/hold.py": "import agentogami.kernel.events\nimport agentogami.kernel.state\n",
    "kernel/events/outbox.py": "import agentogami.kernel.state\nimport agentogami.contracts\n",
    "kernel/state/repo.py": "import agentogami.contracts\n",
}


def _synthetic_kernel(root: Path) -> None:
    _package(root, "__init__.py")
    _package(root, "contracts.py", '"""A leaf."""\n')
    _kernel_skeleton(root)
    for relpath, body in CLEAN_KERNEL.items():
        _package(root, relpath, body)


def _kernel_config(root: Path) -> Path:
    config = root / ".importlinter"
    config.write_text(_sections(_config_text(), KERNEL_RULES), encoding="ascii")
    return config


def test_the_kernel_rules_are_written_in_the_config():
    """Spec 01 section 4.6: both kernel rules are active contracts in `.importlinter`. The layers are
    design section 4.5's, top to bottom."""
    layers = _contract("kernel-layers")
    assert layers["type"] == "layers"
    assert [line.strip() for line in layers["layers"].strip().splitlines()] == [
        "agentogami.hosts",
        "agentogami.kernel.compose",
        "agentogami.kernel.runtime | agentogami.kernel.gateway | agentogami.kernel.dispatch | agentogami.kernel.context",
        "agentogami.kernel.policy | agentogami.kernel.budget",
        "agentogami.kernel.events",
        "agentogami.kernel.state",
        "agentogami.contracts",
    ]
    gateway = _contract("provider-clients-only-in-gateway")
    assert gateway["type"] == "forbidden"
    assert set(gateway["forbidden_modules"].split()) == {"anthropic", "openai", "google"}
    sources = set(gateway["source_modules"].split())
    assert "agentogami.kernel.gateway" not in sources
    assert sources == {"agentogami.hosts", *(f"agentogami.kernel.{c}" for c in KERNEL_COMPONENTS if c != "gateway")}


def test_the_kernel_rules_are_switched_on():
    """Spec 01 section 4.6; work item 02.10 switched the block on with `agentogami/kernel/`. No line of it is
    commented out again, and every layer the rules name is a real package, as a `layers` contract needs
    (the layers are not optional, so a missing or misspelled one fails `lint-imports`)."""
    assert _commented_kernel_lines(_config_text()) == [], "a kernel rule in .importlinter is commented out"
    packages = ["hosts", "kernel", *(f"kernel/{c}" for c in KERNEL_COMPONENTS)]
    missing = [p for p in packages if not (REPO / "agentogami" / p / "__init__.py").is_file()]
    assert missing == [], f"the kernel layers need these packages: {missing}"


def test_a_clean_kernel_tree_keeps_both_kernel_rules(tmp_path):
    """The block's exact text, switched on, passes on a tree whose imports all point down the layers
    (and where only `gateway` imports provider SDKs)."""
    _synthetic_kernel(tmp_path)
    result = _lint_imports(_kernel_config(tmp_path), tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Contracts: 2 kept, 0 broken." in _flat(result), result.stdout


VIOLATIONS = [
    # The layers: upward, sideways and the cycle design section 4.5 names.
    pytest.param(
        "kernel/state/planted.py", "import agentogami.kernel.runtime\n",
        "kernel-layers", "agentogami.kernel.state is not allowed to import agentogami.kernel.runtime", id="state-imports-runtime"),
    pytest.param(
        "kernel/events/planted.py", "import agentogami.kernel.policy\n",
        "kernel-layers", "agentogami.kernel.events is not allowed to import agentogami.kernel.policy", id="events-imports-policy"),
    pytest.param(
        "kernel/runtime/planted.py", "import agentogami.kernel.compose\n",
        "kernel-layers", "agentogami.kernel.runtime is not allowed to import agentogami.kernel.compose", id="runtime-imports-compose"),
    pytest.param(
        "kernel/runtime/planted.py", "import agentogami.kernel.gateway\n",
        "kernel-layers", "agentogami.kernel.runtime is not allowed to import agentogami.kernel.gateway", id="runtime-imports-gateway"),
    pytest.param(
        "kernel/context/planted.py", "def _lazy():\n    import agentogami.kernel.gateway\n",
        "kernel-layers", "agentogami.kernel.context is not allowed to import agentogami.kernel.gateway", id="context-lazily-imports-gateway"),
    pytest.param(
        "kernel/policy/planted.py", "import agentogami.kernel.budget\n",
        "kernel-layers", "agentogami.kernel.policy is not allowed to import agentogami.kernel.budget", id="policy-imports-budget"),
    pytest.param(
        "kernel/compose/planted.py", "import agentogami.hosts\n",
        "kernel-layers", "agentogami.kernel.compose is not allowed to import agentogami.hosts", id="compose-imports-hosts"),
    pytest.param(
        "contracts.py", "import agentogami.kernel.state\n",
        "kernel-layers", "agentogami.contracts is not allowed to import agentogami.kernel.state", id="contracts-imports-state"),
    # Through another module: dispatch reaches runtime by way of a module outside the layers.
    pytest.param(
        "kernel/dispatch/planted.py", "import agentogami.shared\n",
        "kernel-layers", "agentogami.kernel.dispatch is not allowed to import agentogami.kernel.runtime", id="dispatch-reaches-runtime-indirectly"),
    # The choke point: a provider SDK outside the gateway.
    pytest.param(
        "kernel/runtime/planted.py", "import anthropic\n",
        "provider-clients-only-in-gateway", "agentogami.kernel.runtime is not allowed to import anthropic", id="runtime-imports-anthropic"),
    pytest.param(
        "hosts/planted.py", "from openai import AsyncOpenAI\n",
        "provider-clients-only-in-gateway", "agentogami.hosts is not allowed to import openai", id="hosts-imports-openai"),
    pytest.param(
        "kernel/state/planted.py", "def _lazy():\n    from google.genai import Client\n",
        "provider-clients-only-in-gateway", "agentogami.kernel.state is not allowed to import google", id="state-lazily-imports-google"),
]


@pytest.mark.parametrize(("path", "planted", "contract_id", "message"), VIOLATIONS)
def test_a_planted_kernel_import_breaks_its_contract(tmp_path, path, planted, contract_id, message):
    """The block's exact text, switched on, bites: each planted import breaks the contract that owns it
    and prints the importer, so a reversed layer order or a missing source module would show here."""
    _synthetic_kernel(tmp_path)
    _package(tmp_path, "shared.py", "import agentogami.kernel.runtime\n")  # a module outside every layer
    target = tmp_path / "agentogami" / path
    target.write_text((target.read_text(encoding="utf-8") if target.exists() else "") + planted, encoding="utf-8")
    result = _lint_imports(_kernel_config(tmp_path), tmp_path)
    assert result.returncode != 0, f"the planted import passed:\n{result.stdout}"
    assert f"{_contract_name(contract_id)} BROKEN" in _flat(result), result.stdout
    assert message in _flat(result), result.stdout


def test_the_real_tree_keeps_the_kernel_rules_and_every_other_contract(real_tree_lint):
    """Work item 02.10: with the block switched on, the real tree (the state core and the empty kernel
    packages) keeps both kernel rules, and the legacy contracts and `contracts-is-leaf` too."""
    result = real_tree_lint
    assert result.returncode == 0, result.stdout + result.stderr
    for contract_id in ("contracts-is-leaf", *KERNEL_RULES):
        assert f"{_contract_name(contract_id)} KEPT" in _flat(result), result.stdout
    assert "0 broken" in _flat(result), result.stdout
