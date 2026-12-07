"""The construction scans (work item 02.93; compose-context.md section 5 row 02.93; design section 4.1 L225,
L238-239, section 4.5 L349-353, A3 L1366; spec 01 App. A.2 G5-G8).

- `scan_file(path, root)`, `scan_tree(package, *, exclude=("testing",))`: the kernel scan. T01.17's AST scan
  of `agentogami/` (`agentogami/testing/seams/construction.py:scan_file`, `scan_tree`), in the same words, for the
  SDK's other construction paths (G6), changes to a built agent, and a run given a model, tools, capabilities,
  a spec, an output type or instructions of its own, extended to the UI entry points, which run the agent
  with what they are given:
  - `dispatch_request` (`ui/_adapter.py:884`, the AG-UI and Vercel AI adapters), `run_stream_native`
    (`:711`) and `run_stream` (`:816`) take `output_type`, `model`, `instructions`, `toolsets` and
    `capabilities`; they join the run methods;
  - the `AGUIApp(...)` constructor (`ui/ag_ui/app.py:41`: the same keywords) and `create_web_app(...)`
    (`ui/_web/app.py:110`: `models`, `native_tools` and `instructions`, by position too) are called as names
    or attributes; a `*` or `**` splat to them is flagged as well;
  - `native_tools` (G8) joins the replacing arguments;
  - the deprecated `run_mcp_servers(...)` sets a sampling model on every MCP server (G7): the one given, or
    the agent's own when given none (`agent/__init__.py:2853-2875` calls `set_mcp_sampling_model`,
    `:2753-2769`), so every call is flagged, with or without `model=`.
  Every finding of T01.17's scan is a finding here, in the same words: it is a strict superset.
- `scan_client(root) -> ClientCheck`: the client rules of design section 4.5 L353 ("clients import only
  `agentogami.api`, plus `agentogami.testing` in tests ... `agentogami check` reports any monkeypatching of
  `agentogami.*` and any direct import of `pydantic_ai` agents or models") over a client's folder: each
  `ScanProblem` names the module (dotted, from its path under `root`), the line and why. Compose records it in
  the composition report (`Composer.composition_report`); it refuses nothing (02.46's `agentogami check` prints
  it). A client module may not:
  - import a `pydantic_ai` agent or model API: `pydantic_ai.agent`, `pydantic_ai.models` (itself too, unlike
    the kernel), `pydantic_ai.providers`, `pydantic_ai.direct` and `pydantic_ai.embeddings`, or the agent and
    model classes the package root re-exports from them (`Agent`, `AgentSpec`, `Embedder`, `EmbeddingModel`,
    `ConcurrencyLimitedModel`, `limit_model_concurrency`: `pydantic_ai/__init__.py:5-16, 24-29, 112`), in any
    import form, by a literal dynamic import, or through an attribute of an imported `pydantic_ai`;
  - import from `agentogami` anything but `agentogami.api` (and `agentogami.testing` in a test module: under a
    `tests` or `test` folder, `test_*.py`, `*_test.py` or `conftest.py`), the same ways;
  - patch `agentogami`: assign or delete an attribute or item of an `agentogami` module or of a name imported from
    one (A3's `agentogami.x = 1`), or call `setattr`, `delattr`, `setitem`, `delitem`, `patch`, `patch.object`
    or `patch.dict` (the builtins, pytest's `monkeypatch`, `unittest.mock`) on one or on a dotted
    `"agentogami..."` string.
  A star import from `pydantic_ai` or `agentogami` (`from pydantic_ai import *`) is refused as well: it brings in
  every name of the package, `Agent` among them.
  A file that does not parse or decode fails closed. Folders named `__pycache__`, `node_modules` or
  `site-packages`, starting with a dot, or holding `pyvenv.cfg` (a virtualenv, whatever its name) are not the
  client's code.

Both scans parse each file and flag a call by its name and receiver, as
hermes-agent@0a374d167 scripts/check_config_yaml_writers.py does (`_func_name`, `scan_file` L61-94: report
`path:line: why`; `main` L97-116: walk the trees, sorted, without `node_modules`), and follow the names a module
imports, as tests/test_managed_runtime_resolution.py:_ResolutionSiteVisitor (L130-185: `visit_Import` and
`visit_ImportFrom` record aliases, `visit_Call` matches the receiver) and scripts/ci/check_lazy_deps_imports.py:
_import_sites (L97-127: both import forms, `from parent import sub`) do; adapted: no suppress comment, and a
file that does not parse fails closed instead of passing. The client walk prunes the folders that are not the
client's in place, as hermes-agent@0a374d167 scripts/check-windows-footguns.py:iter_files does (L538-549:
`os.walk`, `dirs[:] = ...`; `EXCLUDED_DIRS` L73-87 names `site-packages`), and takes a folder holding
`pyvenv.cfg` for a virtualenv, as tools/environments/local_pythonpath.py:_validated_runtime_venv does (L73-90).
"""

from __future__ import annotations

import ast
import os
from collections.abc import Sequence
from pathlib import Path

from agentogami.validation_reports import ClientCheck, ScanProblem
from agentogami.kernel.compose.validation import _ReportRecord

__all__ = ["ClientCheck", "ScanProblem", "scan_client", "scan_file", "scan_tree"]

_UNPARSABLE = "cannot be parsed, so the scan cannot clear it"

# --------------------------------------------------------------------------------------------
# The kernel scan (G6). Ported from agentogami testing/seams/construction.py (01.17), the bypass scan.
# --------------------------------------------------------------------------------------------

# Construction outside compose: `Agent.from_spec`, `Agent.from_file` (`agent/__init__.py:576, 780`), on `Agent`
# or `AgentSpec`, or a name imported from pydantic_ai under an alias.
_SPEC_LOADERS = frozenset({"from_spec", "from_file"})
_AGENT_NAMES = frozenset({"Agent", "AgentSpec"})
# Changes to a built agent: `override` (`:1780`), `set_mcp_sampling_model` (`:2753`, G7), `instrument_all`
# (`:925`, G2) and `run_mcp_servers` (`:2856`, G7, above); and `direct_call_tool`, which calls the MCP
# server's tool with no `RunContext`, hook or guard (`mcp.py:1028, 2481-2530`).
_REPLACES = "replaces what compose built (G6)"
_MUTATORS = {
    "direct_call_tool": "calls an MCP tool with no hook or guard (G6)",
    "instrument_all": _REPLACES,
    "override": _REPLACES,
    "run_mcp_servers": "sets a sampling model on every MCP server, the agent's own when given none (G7)",
    "set_mcp_sampling_model": _REPLACES,
}
# Run entry points (`agent/abstract.py:255, 452, 606, 917, 1082`; `agent/__init__.py:1054`), the `to_*` methods
# (`agent/abstract.py:1668, 1790, 1851, 1894`; `agent/__init__.py:2771`) and the UI adapters' (above), and the
# arguments that replace what compose built (`iter`'s signature; `builtin_tools` and `native_tools` add
# provider-run tools, G8; `output_type` reopens G5). `**` could carry any of them.
_RUN_METHODS = frozenset({
    "iter", "run", "run_sync", "run_stream", "run_stream_sync", "run_stream_events",
    "to_ag_ui", "to_a2a", "to_web", "to_cli", "to_cli_sync",
    "dispatch_request", "run_stream_native",
})
# The UI apps, called as a name or an attribute, with their positional parameters (`create_web_app` takes every
# argument by position; `AGUIApp` only the agent).
_UI_APPS: dict[str, tuple[str, ...]] = {
    "AGUIApp": ("agent",),
    "create_web_app": ("agent", "models", "native_tools", "deps", "model_settings", "instructions", "html_source"),
}
_RUN_ARGUMENTS = frozenset({
    "model", "models", "toolsets", "capabilities", "spec", "output_type", "builtin_tools", "native_tools",
    "instructions",
})
_PASSES = "the run replaces what compose built (G6)"


def _func_name(node: ast.AST) -> str | None:
    # Ported from hermes-agent@0a374d167 scripts/check_config_yaml_writers.py:_func_name
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def scan_file(path: Path, root: Path) -> list[str]:
    """`path:line: why` for each construction path in one file of the kernel, relative to `root`."""
    # Adapted from hermes-agent@0a374d167 scripts/check_config_yaml_writers.py:scan_file
    src = path.read_text(encoding="utf-8-sig")
    rel = path.relative_to(root).as_posix()
    try:
        tree = ast.parse(src, filename=rel)
    except SyntaxError as error:
        return [f"{rel}:{error.lineno or 0}: {_UNPARSABLE}"]
    agent_names = set(_AGENT_NAMES)
    for node in ast.walk(tree):
        # As hermes-agent@0a374d167 tests/test_managed_runtime_resolution.py:
        # _ResolutionSiteVisitor.visit_ImportFrom follows `from shutil import which as w`.
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "pydantic_ai":
            agent_names.update(alias.asname or alias.name for alias in node.names if alias.name in _AGENT_NAMES)
    problems = [
        (node.lineno, f"{rel}:{node.lineno}: {why}")
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and (why := _construction(node, agent_names))
    ]
    return [line for _, line in sorted(problems)]


def _construction(node: ast.Call, agent_names: set[str]) -> str | None:
    func = node.func
    name = _func_name(func)
    if name in _UI_APPS:
        passed = _replacing(node, _UI_APPS[name])
        dot = "." if isinstance(func, ast.Attribute) else ""
        return f"{dot}{name}() passes {passed}: {_PASSES}" if passed else None
    if not isinstance(func, ast.Attribute) or name is None:
        return None
    if name in _SPEC_LOADERS and (receiver := _func_name(func.value)) in agent_names:
        return f"{receiver}.{name}() builds an agent outside compose (G6)"
    if name in _MUTATORS:
        return f".{name}() {_MUTATORS[name]}"
    if name in _RUN_METHODS and (passed := _replacing(node, ())):
        return f".{name}() passes {passed}: {_PASSES}"
    return None


def _replacing(node: ast.Call, positional: tuple[str, ...]) -> str:
    """The replacing arguments a call passes, by position (a function that takes them so), splat or keyword."""
    passed = []
    if positional:
        for index, arg in enumerate(node.args):
            if isinstance(arg, ast.Starred):
                passed.append("*")
            elif index < len(positional) and positional[index] in _RUN_ARGUMENTS:
                passed.append(positional[index])
    passed += [kw.arg or "**" for kw in node.keywords if kw.arg is None or kw.arg in _RUN_ARGUMENTS]
    return ", ".join(passed)


def scan_tree(package: Path, *, exclude: Sequence[str] = ("testing",)) -> list[str]:
    """The kernel scan over a package directory, without its `exclude` subpackages; paths are relative to the
    package's parent (`agentogami/...`)."""
    
    files = sorted(
        path
        for path in package.rglob("*.py")
        if path.relative_to(package).parts[0] not in exclude and "__pycache__" not in path.parts
    )
    return [problem for path in files for problem in scan_file(path, package.parent)]


# --------------------------------------------------------------------------------------------
# The client scan (design section 4.5 L353).
# --------------------------------------------------------------------------------------------


_MODEL = "a client takes no pydantic_ai agent or model: compose builds them (design section 4.5 L353)"
_API = "a client imports only agentogami.api, and agentogami.testing in its tests (design section 4.5 L353)"
_PATCH = "a client never changes agentogami (design section 4.5 L353)"
_ROOTS = ("agentogami", "pydantic_ai")
# The SDK's agent and model packages, the provider clients, a direct model call and the embedder (as the
# gateway's choke point, tests/kernel/gateway/test_gateway_choke_point.py:OFF_LIMITS), and the names its root
# re-exports from them.
_SDK_MODULES = frozenset({"agent", "models", "providers", "direct", "embeddings"})
_SDK_NAMES = frozenset({"Agent", "AgentSpec", "ConcurrencyLimitedModel", "limit_model_concurrency", "Embedder", "EmbeddingModel"})
_PATCHERS = frozenset({"setattr", "delattr", "setitem", "delitem", "patch"})
_PATCH_METHODS = frozenset({"object", "dict"})  # `patch.object`, `patch.dict`
_DYNAMIC_IMPORTS = frozenset({"__import__", "import_module"})
_NOT_CLIENT_CODE = frozenset({"__pycache__", "node_modules", "site-packages"})
_VENV_MARKER = "pyvenv.cfg"


def scan_client(root: Path) -> ClientCheck:
    """The client scan of the folder `root` (see the module docstring). Reads files: call it off the event loop
   . Raises `NotADirectoryError` when `root` is not a folder, rather than clearing nothing."""
    if not root.is_dir():
        raise NotADirectoryError(f"{root}: the client scan reads a folder")
    problems = [problem for path in _client_files(root) for problem in _scan_client_file(path, root)]
    return ClientCheck(problems=tuple(sorted(problems, key=lambda problem: (problem.module, problem.line, problem.why))))


def _client_files(root: Path) -> list[Path]:
    """The `.py` files under `root`, sorted, without the folders that are not the client's code (a folder of
    `root` itself is never pruned: the caller named it)."""
    # Adapted from hermes-agent@0a374d167 scripts/check-windows-footguns.py:iter_files (L538-549, the pruning
    # walk) and tools/environments/local_pythonpath.py:_validated_runtime_venv (L73-90, `pyvenv.cfg`).
    files = []
    for folder, dirs, names in os.walk(root):
        dirs[:] = [
            name
            for name in dirs
            if not (name.startswith(".") or name in _NOT_CLIENT_CODE or os.path.isfile(os.path.join(folder, name, _VENV_MARKER)))
        ]
        files += [Path(folder, name) for name in names if name.lower().endswith(".py")]
    return sorted(files)


def _scan_client_file(path: Path, root: Path) -> list[ScanProblem]:
    rel = path.relative_to(root)
    parts = list(rel.with_suffix("").parts)
    module = ".".join(parts[:-1] if parts[-1] == "__init__" else parts) or rel.stem
    test = any(part in ("tests", "test") for part in rel.parts[:-1]) or (
        rel.name.startswith("test_") or rel.name.endswith("_test.py") or rel.name == "conftest.py"
    )
    try:
        tree = ast.parse(path.read_bytes().decode("utf-8-sig"), filename=rel.as_posix())
    except (SyntaxError, UnicodeDecodeError, ValueError) as error:
        return [ScanProblem(module=module, line=getattr(error, "lineno", None) or 0, why=_UNPARSABLE)]
    return [ScanProblem(module=module, line=line, why=why) for line, why in _client_sites(tree, test)]


def _client_sites(tree: ast.AST, test: bool) -> list[tuple[int, str]]:
    bound = _bound(tree)
    found: list[tuple[int, str]] = []
    patched: set[int] = set()  # the nodes of a patch's target, so the same chain is not reported twice
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if why := _refused(alias.name, test):
                    found.append((node.lineno, f"imports {alias.name}: {why}"))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            # As hermes-agent@0a374d167 scripts/ci/check_lazy_deps_imports.py:_import_sites: a module and its
            # names (`from agentogami import api` imports `agentogami.api`).
            if node.module in _ROOTS:
                for alias in node.names:  # `*` is every name of the package: `Agent` among them
                    if why := _refused(f"{node.module}.{alias.name}", test):
                        found.append((node.lineno, f"imports {node.module}.{alias.name}: {why}"))
            elif why := _refused(node.module, test):
                found.append((node.lineno, f"imports {node.module}: {why}"))
        elif isinstance(node, ast.Call):
            name = _func_name(node.func)
            target = node.args[0] if node.args else None
            if name in _DYNAMIC_IMPORTS and isinstance(target, ast.Constant) and isinstance(target.value, str):
                if why := _refused(target.value, test):
                    found.append((node.lineno, f"imports {target.value}: {why}"))
            elif target is not None and (
                name in _PATCHERS
                or (isinstance(node.func, ast.Attribute) and name in _PATCH_METHODS and _func_name(node.func.value) == "patch")
            ):
                if patch := _patched_by_call(target, node.args[1:2], bound):
                    found.append((node.lineno, f"patches {patch}: {_PATCH}"))
                    patched.update(id(sub) for sub in ast.walk(target))
        elif isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete)):
            targets = node.targets if isinstance(node, (ast.Assign, ast.Delete)) else [node.target]
            for target in _flat(targets):
                held = target.value if isinstance(target, ast.Subscript) else target
                path = _path(held, bound) if isinstance(target, (ast.Attribute, ast.Subscript)) else None
                if path and path.split(".")[0] == "agentogami":
                    found.append((node.lineno, f"patches {path}: {_PATCH}"))
                    patched.update(id(sub) for sub in ast.walk(target))
    for node in ast.walk(tree):
        
        # an attribute chain from an imported name reaches what the import could not, flagged at its first
        # refused link.
        if isinstance(node, ast.Attribute) and id(node) not in patched:
            path = _path(node, bound)
            parent = _path(node.value, bound)
            if path and (why := _refused(path, test, reached=True)) and not (parent and _refused(parent, test, reached=True)):
                found.append((node.lineno, f"reaches {path}: {why}"))
    return sorted(found)


def _refused(path: str, test: bool, *, reached: bool = False) -> str | None:
    """Why a client may not import (or, `reached`, use through an attribute) the dotted `path`, or `None`. A
    bare `agentogami` is refused as an import; as the start of a chain it is only a name."""
    parts = path.split(".")
    if parts[0] == "pydantic_ai":
        return _MODEL if len(parts) >= 2 and (parts[1] in _SDK_MODULES or parts[1] in _SDK_NAMES or parts[1] == "*") else None
    if parts[0] == "agentogami":
        if len(parts) == 1:
            return None if reached else _API
        return None if parts[1] == "api" or (test and parts[1] == "testing") else _API
    return None


def _bound(tree: ast.AST) -> dict[str, str]:
    """The dotted path each name denotes, for the names an import binds to `agentogami`, `pydantic_ai` or below,
    one table for the whole tree. `agentogami` and `pydantic_ai` denote themselves even unimported (A3's
    `agentogami.x = 1`)."""
    
    bound = {root: root for root in _ROOTS}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in _ROOTS:
                    bound[alias.asname or root] = alias.name if alias.asname else root
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module.split(".")[0] in _ROOTS:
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


def _patched_by_call(target: ast.expr, rest: list[ast.expr], bound: dict[str, str]) -> str | None:
    """What a `setattr`-like call patches in `agentogami`: a dotted `"agentogami..."` string, or an `agentogami` object
    and the attribute named next."""
    if isinstance(target, ast.Constant) and isinstance(target.value, str):
        text = target.value
        return text if text == "agentogami" or text.startswith("agentogami.") else None
    path = _path(target, bound)
    if not path or path.split(".")[0] != "agentogami":
        return None
    if rest and isinstance(rest[0], ast.Constant) and isinstance(rest[0].value, str):
        return f"{path}.{rest[0].value}"
    return path


def _flat(targets: list[ast.expr]) -> list[ast.expr]:
    """Assignment targets, with tuple and list targets unpacked."""
    flat: list[ast.expr] = []
    for target in targets:
        if isinstance(target, (ast.Tuple, ast.List)):
            flat += _flat(list(target.elts))
        elif isinstance(target, ast.Starred):
            flat += _flat([target.value])
        else:
            flat.append(target)
    return flat
