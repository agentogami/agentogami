"""brain.ext.scaffold — brain-generated tool code, generation to registry
(SCAFFOLD-SAFETY §§1–6; cards: tool_def_dispatch, sandboxing_guardrails).

The pipeline that turns a brain-authored tool into a registered domain tool
without ever trusting the brain. Fixed order (§1), each step engine-run, each
its own gate — NO layer substitutes for another:

    scaffold_tool (brain writes files, TOOLS authority)
      -> static_check (engine, AST — §3 DON'T list, structural not keyword)
      -> run_sandbox_tests (engine, in the LOCKED tier — §4; fail-closed)
      -> capability summary + diff to the user
      -> user_confirmed{subject: tool} bound to the manifest hash (§5)
      -> register_tool (engine writes the registry record — §6)

The manifest (§2) is the ONLY source of a tool's permissions: code that
exceeds it fails static checks; the runtime enforces it regardless (defense in
depth). ``sandbox_tests_passed`` and ``user_confirmed`` are the ONLY setters
of the ``tools_tested`` / ``tool_registered`` gates (PLATFORM-CONTRACTS §4.2) —
this module emits them through the WorkspaceStore, never fakes them.

Group-3/platform: nothing in the core imports this module. Stdlib only.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import posixpath
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from brain.ext.scaffold_sandbox import (
    EgressPolicy,
    RefusingSandbox,
    Sandbox,
    SandboxError,
    SandboxPolicy,
    SandboxTier,
    is_sandbox_error,
    resolve_within,
)
from agentogami.api import looks_like_secret

if TYPE_CHECKING:
    from brain.ext.workspace import WorkspaceStore

__all__ = [
    "ScaffoldManifest", "ScaffoldError", "StaticCheckError",
    "static_check", "check_test_composition", "sandbox_policy_for",
    "run_sandbox_tests", "run_sandbox_tests_with_runner", "scaffold_tool",
    "register_tool", "manifest_hash",
    "approval_hash", "list_scaffolded", "VETTED_DEPENDENCIES", "DELIVERED_DEPENDENCIES",
]

# §3 vetted dependency set: the import names of the packages the sandbox image carries
# (deploy/sandbox/requirements.image.txt) plus the standard library, which `_check_module` allows on its own. Code that
# imports anything else dies on ImportError in the sandbox, so it is refused here, before the client is asked (B1-04,
# (3)). The file is not shipped with this package, so the names are written out and
# tests/test_ext_scaffold.py:test_b104_the_vetted_set_is_the_sandbox_images_packages_and_nothing_else fails when the
# two differ. A pinned extra package is added to the image's requirements file, then here. The GPL
# `mysqlclient` is never listed; database access is the trusted SQL helper's.
VETTED_DEPENDENCIES = frozenset({
    "certifi", "dateutil", "h11", "httpcore", "httpx", "idna", "numpy",
    "pandas", "pytz", "six", "typing_extensions", "tzdata",
})
# ... except `anyio`, which the image carries for httpx: it starts processes (`anyio.run_process`) and opens sockets
# (`connect_tcp`), which `subprocess` and `socket` are refused for. The image's packages are each vetted or listed here.
# W7b ((3)): a custom tool ships and runs in the delivered agent's own host process (Go live, the appliance, an
# exported project: `pip install agentogami[kernel,service]`, hosts/custom_tools.py), not in the sandbox image. So a tool
# may import only the vetted packages that host installs too: the HTTP client and its parts. pandas, numpy and the date
# packages are in the sandbox image only (run_code can still use them to explore data). tests/test_ext_scaffold.py:
# test_w7b_a_tool_imports_only_the_vetted_packages_the_delivered_agents_host_installs keeps this the intersection.
DELIVERED_DEPENDENCIES = frozenset({"certifi", "h11", "httpcore", "httpx", "idna", "typing_extensions"})

# Modules always refused (§3): exec/network-raw/process/dynamic-import
# surfaces. subprocess & socket are the raw exec/exfil primitives; importlib
# is a dynamic-import primitive equivalent to __import__; builtins/gc/inspect
# reach the object graph. Refused outright, never egress-gated.
_ALWAYS_FORBIDDEN_MODULES = frozenset({
    "subprocess", "socket", "ctypes", "multiprocessing", "signal",
    "resource", "pty", "fcntl", "mmap", "marshal", "pickle", "shelve",
    "importlib", "imp", "builtins", "gc", "inspect", "code", "codeop",
    "runpy", "cffi",
    # review 2: `operator.attrgetter` and `string.Formatter().get_field` reach attributes named by a string
    "operator", "string",
})
# review 2: names that reach any attribute or namespace by a string, refused wherever they appear (a bare `g = getattr`
# or a default `g=getattr` escaped the call-only check)
# recheck (review 4, R1): and `type`, whose three-argument form sets dunder names as dict keys, which no name rule sees
_INDIRECTION_NAMES = frozenset({"getattr", "setattr", "delattr", "vars", "globals", "locals", "type"})
# Network modules: refused UNLESS egress is declared (§3). The sandbox enforces
# the actual host at runtime (SC4); the static layer only gates the capability.
_NETWORK_MODULES = frozenset({
    "urllib", "http", "requests", "httpx", "httpcore", "h11", "aiohttp", "ftplib", "telnetlib",
    "smtplib", "poplib", "imaplib", "asyncio", "websocket", "websockets",
})
# File-open modules whose APIs escape the open() literal-path check: refused
# unless a declared path is used (io.open / pathlib / codecs.open / os.open).
_FILE_MODULES = frozenset({"io", "pathlib", "codecs", "tempfile", "shutil",
                           "glob", "fileinput", "linecache"})
# Of `io`, only the in-memory classes, which
# open nothing; every other member (`io.open`, `io.FileIO`, `io.open_code`, the file wrappers) stays refused, and so does `io`
# itself as a value (passed, stored or returned, where no attribute check follows it).
_IO_IN_MEMORY = frozenset({"StringIO", "BytesIO"})
_FORBIDDEN_CALLS = frozenset({"eval", "exec", "compile", "__import__",
                              "globals", "vars", "getattr", "setattr",
                              "delattr", "input", "breakpoint", "memoryview"})
# os attributes that are the process/exec/env surface (§3). Any attribute
# access to one of these on a name bound to `os` is refused.
_OS_SENSITIVE_ATTRS = frozenset({
    "environ", "getenv", "putenv", "unsetenv", "system", "popen", "spawnl",
    "spawnle", "spawnlp", "spawnlpe", "spawnv", "spawnve", "spawnvp",
    "spawnvpe", "execl", "execle", "execlp", "execlpe", "execv", "execve",
    "execvp", "execvpe", "fork", "forkpty", "setuid", "setgid", "seteuid",
    "setegid", "open", "fdopen", "dup", "dup2", "pipe", "kill", "abort", "_exit",
})
# B3-01: code under test may not end the process before the driver has counted its tests (exit/quit/SystemExit,
# sys.exit, os._exit above) and may not hold the driver's verdict marker. The verdict is the nonce line the driver prints,
# so this is a clear refusal for the model, not the gate.
_EXIT_NAMES = frozenset({"exit", "quit", "SystemExit"})
# ... and may not reach the driver's nonce through the process or the stack: the process's own copy of the command line,
# frames and their locals and globals, the traceback of a caught exception, the traceback module's stack walkers, trace and
# profile hooks. Refused by name wherever they appear (`sys.exception` below: a bare `exception` is an ordinary name, as in
# `log.exception(...)`). The last round of this hardening: anything further is technical debt.
_FRAME_NAMES = frozenset({"orig_argv", "_getframe", "exc_info", "tb_frame", "f_back", "f_locals", "f_globals",
                          "gi_frame", "cr_frame", "walk_stack", "walk_tb", "_current_frames", "settrace", "setprofile"})
_SYS_REFUSED = frozenset({"exit", "exception"})
# step 1 (security review 1 of the pure-tool branch): the attribute prefixes of frames, generators, coroutines, async
# generators, tracebacks and code objects (an async generator's `ag_frame` reached `f_builtins`), and the string methods that
# walk attributes and indexes inside a format string, where the syntax tree never sees them (`"{0.__globals__}".format(f)`).
_FRAME_PREFIXES = ("ag_", "gi_", "cr_", "f_", "tb_", "co_")
_FORMAT_METHODS = frozenset({"format", "format_map"})
_VERDICT_MARKER = "SANDBOX_TESTS_OK"
# Dunder attributes that are the standard sandbox-escape / object-graph
# primitives (().__class__.__base__.__subclasses__(), f.__globals__, etc.).
# No legitimate use in a scaffolded domain tool — refused wherever they appear.
_FORBIDDEN_DUNDERS = frozenset({
    "__class__", "__bases__", "__base__", "__subclasses__", "__mro__",
    "__globals__", "__builtins__", "__import__", "__dict__", "__getattribute__",
    "__subclasshook__", "__code__", "__closure__", "__func__", "__self__",
    "__module__", "__loader__", "__spec__", "__reduce__", "__reduce_ex__",
})
# SQL keywords: a string literal containing one, built dynamically, is a
# string-built query (§3 / VAULT §7.3 — bound parameters only).
_SQL_RE = re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE|DROP|CREATE|ALTER|"
                     r"UNION|WHERE|FROM)\b", re.IGNORECASE)
_EXECUTE_METHODS = frozenset({"execute", "executemany", "executescript"})
# SELECT-only re-check for a constant SQL string (VAULT §7.3: the static layer
# re-performs this, not just the runtime). WITH ... SELECT (CTE) is allowed.
_SELECT_ONLY_STATIC = re.compile(r"^\s*(WITH|SELECT)\b", re.IGNORECASE)
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_WIN_DRIVE = re.compile(r"^[A-Za-z]:")   # reject C:\… absolute paths in open()

_MANIFEST_FIELDS = ("name", "version", "purpose", "side_effects",
                    "secret_refs", "egress", "dependencies", "reads",
                    "writes", "traces_to")


class ScaffoldError(ValueError):
    """A scaffold-pipeline operation that cannot proceed — reason + fix."""


class StaticCheckError(ScaffoldError):
    """Generated code violates the §3 DON'T list. Names the line and the fix."""


@dataclass(frozen=True)
class ScaffoldManifest:
    """The declaration manifest (§2) — the tool's permission surface."""

    name: str
    version: int
    purpose: str
    side_effects: bool
    secret_refs: tuple[str, ...]
    egress: tuple[str, ...]
    dependencies: tuple[str, ...]
    reads: tuple[str, ...]
    writes: tuple[str, ...]
    traces_to: tuple[str, ...]

    @classmethod
    def from_dict(cls, d: dict) -> "ScaffoldManifest":
        missing = [f for f in _MANIFEST_FIELDS if f not in d]
        if missing:
            raise ScaffoldError(
                f"tool manifest missing required field(s) {missing} "
                "(SCAFFOLD-SAFETY §2)")
        name = d["name"]
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise ScaffoldError(
                f"bad tool name {name!r}: must match [a-z][a-z0-9_]{{0,63}} "
                "(no path separators, no traversal)")
        if not isinstance(d["version"], int) or isinstance(d["version"], bool) or d["version"] < 1:
            raise ScaffoldError("manifest version must be a positive int")
        if not isinstance(d["side_effects"], bool):
            raise ScaffoldError("manifest side_effects must be a bool")
        return cls(
            name=name, version=d["version"], purpose=str(d["purpose"]),
            side_effects=d["side_effects"],
            secret_refs=tuple(d["secret_refs"]), egress=tuple(d["egress"]),
            dependencies=tuple(d["dependencies"]), reads=tuple(d["reads"]),
            writes=tuple(d["writes"]), traces_to=tuple(d["traces_to"]))

    def to_dict(self) -> dict:
        return {"name": self.name, "version": self.version,
                "purpose": self.purpose, "side_effects": self.side_effects,
                "secret_refs": list(self.secret_refs),
                "egress": list(self.egress),
                "dependencies": list(self.dependencies),
                "reads": list(self.reads), "writes": list(self.writes),
                "traces_to": list(self.traces_to)}


_VERSION_TEXT = re.compile(r"^[vV]?(\d{1,6})(?:\.\d{1,6}){0,2}$")


def numbered_manifest(manifest: dict, latest: int = 0, holds=lambda numbered: False) -> tuple[dict, str | None]:
    """(the manifest with its tool version as the platform stores it, a fact for the result or None when it was already so).

    The version numbers the tool's own immutable files, so the platform can number a proposal that does not: a missing version,
    or one below 1 ("0.1.0"), takes the number after `latest` (the newest stored one), or `latest` itself when the store already
    `holds` exactly these files under it. "2", "v2", 2.0 and "2.0.1" are version 2. Anything else ("latest", -1, true) is
    returned as sent, and `ScaffoldManifest.from_dict` refuses it. Nothing here allows replacing a version: other files under a
    stated number are still refused."""
    if not isinstance(manifest, dict):
        return manifest, None
    sent = manifest.get("version")
    if isinstance(sent, int) and not isinstance(sent, bool) and sent >= 1:
        return manifest, None
    text = "0" if sent is None or sent == "" else str(sent).strip()
    match = None if isinstance(sent, bool) or not isinstance(sent, (str, int, float, type(None))) else _VERSION_TEXT.match(text)
    if match is None or (isinstance(sent, float) and not sent.is_integer()):
        return manifest, None
    version = int(match.group(1)) or (latest if latest and holds({**manifest, "version": latest}) else latest + 1)
    why = "had no version" if sent is None or sent == "" else f"said version {text}"
    return {**manifest, "version": version}, f"The manifest {why}, so the platform stored it as version {version}."


def manifest_hash(manifest: ScaffoldManifest) -> str:
    """sha256 over the canonical manifest (the declared capability surface)."""
    canonical = json.dumps(manifest.to_dict(), sort_keys=True,
                           separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def approval_hash(store: "WorkspaceStore", ws_id: str, name: str,
                  version: int) -> str:
    """sha256 over the manifest AND the code AND the tests the user reviewed —
    what the ``user_confirmed{subject: tool}`` binds to (§5 / hard-rule 2:
    confirmation commits the EXACT reviewed capability, INCLUDING the code
    diff). Binding the manifest alone let approved code be swapped before
    registration (adversarial review 2026-07-10); the code hash closes it."""
    base = f"tools/{name}/v{version}"
    h = hashlib.sha256()
    for rel in ("manifest.json", "tool.py", "test_tool.py"):
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(store.read_file(ws_id, f"{base}/{rel}").encode("utf-8"))
        h.update(b"\0")
    return "sha256:" + h.hexdigest()


# --------------------------------------------------------------------------- #
# §3 — static checks (AST-level, engine-run, BEFORE any execution)
# --------------------------------------------------------------------------- #

def static_check(code: str, manifest: ScaffoldManifest, *, own: frozenset[str] | None = None) -> None:
    """Refuse code that exceeds its manifest. Structural (AST), never keyword-
    matching. Raises
    :class:`StaticCheckError` naming the line and the fix on the FIRST
    violation; returns ``None`` when the code is within its declared surface.

    HONEST POSTURE (SCAFFOLD-SAFETY threat model + sandboxing_guardrails card
    §6): an AST checker is best-effort defense-in-depth, NOT a proof of safety
    — a determined adversary can express intent in ways no structural check
    fully enumerates. This layer refuses the known §3 DON'T patterns AND the
    standard escape primitives (aliased/indirect imports, getattr/importlib
    dynamic access, object-graph dunders); the CONTAINER SANDBOX (§4.2) is the
    REAL boundary, and the read-only DB credential (VAULT §7.1) is the real
    DB backstop. No single layer is trusted (§ preamble).

    `own` is given for a tool's TESTS only: the names of the functions and classes its tool.py defines, which a test may
    import from the tool by the tool's own name (`from weekly_figures import weekly_figures`); the tests run in the tool's
    module, so the import resolves to it. Nothing else is importable that way."""
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        raise StaticCheckError(
            f"generated code does not parse (line {exc.lineno}): {exc.msg}"
        ) from exc
    _static_checker(tree, manifest, own)


def own_names(code: str) -> frozenset[str]:
    """What a tool's tests may import from the tool itself: the functions and classes its code defines at the top, by a
    name that does not start with `_` (never a module it imported, a constant, or a name the runner gives it)."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return frozenset()
    return frozenset(node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                     and not node.name.startswith("_"))


def _static_checker(tree: ast.AST, manifest: ScaffoldManifest, own: frozenset[str] | None = None) -> "_StaticChecker":
    checker = _StaticChecker(manifest, own)
    checker.visit(tree)
    return checker


def _open_paths(code: str, manifest: ScaffoldManifest) -> list[tuple[str, str]]:
    """The literal open() paths of statically-checked code, each with the
    declared reads/writes dir it falls under (raises like :func:`static_check`)."""
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        raise StaticCheckError(
            f"generated code does not parse (line {exc.lineno}): {exc.msg}"
        ) from exc
    return list(_static_checker(tree, manifest).open_paths)


def _fold_str(node: ast.AST) -> str | None:
    """Constant-fold a string literal / concatenation / str-literal .join into
    its assembled value (or None if any part is non-constant). Defeats the
    'split the credential/SQL across fragments' bypass: 'AK' + 'IA…' is folded
    before the credential/SQL scan sees it."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _fold_str(node.left), _fold_str(node.right)
        return None if left is None or right is None else left + right
    if isinstance(node, ast.JoinedStr):        # f-string: only the literal parts
        parts = [v.value for v in node.values
                 if isinstance(v, ast.Constant) and isinstance(v.value, str)]
        return "".join(parts) if parts else ""
    # "sep".join(["a","b"]) with all-literal elements
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
            and node.func.attr == "join" \
            and isinstance(node.func.value, ast.Constant) \
            and node.args and isinstance(node.args[0], (ast.List, ast.Tuple)):
        sep = node.func.value.value
        elems = [_fold_str(e) for e in node.args[0].elts]
        if all(e is not None for e in elems):
            return sep.join(elems)  # type: ignore[arg-type]
    return None


class _StaticChecker(ast.NodeVisitor):
    def __init__(self, manifest: ScaffoldManifest, own: frozenset[str] | None = None) -> None:
        self.m = manifest
        self._own = own            # A test's imports from its own tool (`static_check`)
        self._io_names: set[str] = set()       # names bound to the `io` module itself
        self._io_bases: set[int] = set()       # the Name nodes that are the base of an `io.<member>` read
        self._stdlib = set(getattr(sys, "stdlib_module_names", frozenset()))
        self._egress_declared = bool(manifest.egress)
        # binding name -> the module it resolves to (defeats `import os as o`
        # and `from x import y` aliasing). Populated as imports are visited;
        # attribute/call guards resolve against it, not literal source names.
        self._bound_module: dict[str, str] = {}
        # names bound to the builtin open (o = open) or to a forbidden call.
        self._open_aliases: set[str] = {"open"}
        # (path, declared dir) of every literal open() that passed — the
        # resolved-path check runs on these against the disk (G2-sbx-C3).
        self.open_paths: list[tuple[str, str]] = []

    def _refuse(self, node: ast.AST, msg: str) -> None:
        line = getattr(node, "lineno", "?")
        raise StaticCheckError(f"line {line}: {msg}")

    # -- imports (record bindings, then check) ------------------------------ #
    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            top = alias.name.split(".")[0]
            if self._own is not None and top == self.m.name:
                self._refuse(node, f"`import {top}` is refused: a test imports its tool's own functions and classes by "
                                   f"name, `from {top} import {top}`")
            self._check_module(node, top)
            bound = alias.asname or top
            self._bound_module[bound] = top
            if top == "io":
                if alias.name != "io":
                    self._refuse(node, f"import of {alias.name!r} is refused: of io a tool uses only its in-memory "
                                       "StringIO and BytesIO")
                self._io_names.add(bound)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level:
            self._refuse(node, "a relative import is refused: a tool is one file and imports only the standard "
                               "library and the vetted packages by their own names")
        top = (node.module or "").split(".")[0]
        if self._own is not None and node.module == self.m.name:
            for a in node.names:
                if a.name not in self._own:
                    self._refuse(node, f"`from {top} import {a.name}` is refused: a test imports from its own tool only "
                                       "the functions and classes its tool.py defines (" + (", ".join(sorted(self._own))
                                       or "none") + ")")
            self.generic_visit(node)
            return
        if top == "io" and (node.module != "io" or any(a.name not in _IO_IN_MEMORY for a in node.names)):
            self._refuse(node, f"`from {node.module} import {', '.join(a.name for a in node.names)}` is refused: of io a "
                               "tool uses only its in-memory StringIO and BytesIO; file access goes through open() with a "
                               "literal path under a declared reads/writes dir")
        if top == "os":
            for a in node.names:
                if a.name in _OS_SENSITIVE_ATTRS:
                    self._refuse(node, f"`from os import {a.name}` is refused — "
                                       "the process/exec/env surface is not "
                                       "available to scaffolded tools; secrets "
                                       "arrive ONLY as resolved refs (§3)")
        for a in node.names:
            if a.name in _FRAME_NAMES:
                self._refuse(node, f"`from {top} import {a.name}` is refused — "
                                   "a tool or its tests may not read the "
                                   "process or the stack (B3-01)")
        if top == "sys" and any(a.name in _SYS_REFUSED for a in node.names):
            self._refuse(node, "`from sys import exit` (or `exception`) is "
                               "refused — a tool or its tests may not end the "
                               "process or read the stack; return or raise "
                               "instead (B3-01)")
        if top in _ALWAYS_FORBIDDEN_MODULES:
            self._refuse(node, f"`from {top} import ...` is refused — {top!r} "
                               "is a forbidden module (§3)")
        self._check_module(node, top)
        # `from x import name` binds `name`; treat a name bound to a forbidden
        # module's member as tainted for the bare-call guard.
        for a in node.names:
            self._bound_module[a.asname or a.name] = top
        self.generic_visit(node)

    def _check_module(self, node: ast.AST, top: str) -> None:
        if top in _ALWAYS_FORBIDDEN_MODULES:
            self._refuse(node, f"import of {top!r} is refused outright "
                               "(raw exec / dynamic-import / object-graph "
                               "surface, §3)")
        if top in _NETWORK_MODULES and not self._egress_declared:
            self._refuse(node, f"network import {top!r} requires a declared "
                               "egress host in the manifest (empty egress = no "
                               "network, §3); add the host to `egress`")
        if top in _NETWORK_MODULES:
            return                          # allowed: sandbox enforces host
        if top == "io":
            return                          # Its members are checked where they are read
        if top in _FILE_MODULES:
            self._refuse(node, f"import of {top!r} is refused — file access "
                               "goes through open() with a literal path under "
                               "a declared reads/writes dir (§3); these modules "
                               "escape that check")
        # §3 / §2: a non-stdlib import must be BOTH in the vetted set AND
        # DECLARED in the manifest — otherwise the approval card (which renders
        # from the manifest) understates the tool's real dependency surface
        # (two-agent review 2026-07-10). stdlib is always allowed.
        if top in self._stdlib:
            return
        if top not in VETTED_DEPENDENCIES:
            self._refuse(node, f"import of {top!r} is refused (not stdlib and "
                               f"not vetted); the vetted set is "
                               f"{sorted(VETTED_DEPENDENCIES)} (§3 — additions "
                               "are a recorded platform decision, never a "
                               "per-tool install)")
        if top not in DELIVERED_DEPENDENCIES:
            self._refuse(node, f"import of {top!r} is refused: a custom tool "
                               "runs in the delivered agent, which does not "
                               f"have {top!r}; besides the standard library a "
                               "tool may import "
                               f"{sorted(DELIVERED_DEPENDENCIES)} (W7b; "
                               "explore data with pandas in run_code instead)")
        if top not in self.m.dependencies:
            self._refuse(node, f"import of {top!r} is refused — it is vetted "
                               "but NOT declared in the manifest's "
                               "`dependencies`; declare it so the approval card "
                               "shows the real dependency surface (§2/§3)")

    # -- attribute access: module.sensitive, dunders ----------------------- #
    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr.startswith(_FRAME_PREFIXES) or node.attr.startswith("__"):
            self._refuse(node, f"access to {node.attr} is refused — a tool or its tests may not reach a frame, a "
                               "generator, a traceback, code or a dunder attribute")
        if node.attr in _FORMAT_METHODS and not self._plain_format(node.value):
            self._refuse(node, f".{node.attr} is refused here: its format string walks attributes or indexes (or is "
                               "not a plain literal); use an f-string or format plain fields only, like "
                               "'{} and {}'.format(a, b)")
        if node.attr in _FRAME_NAMES:
            self._refuse(node, f"access to {node.attr} is refused — a tool or "
                               "its tests may not read the process or the "
                               "stack (B3-01)")
        if node.attr in _FORBIDDEN_DUNDERS:
            self._refuse(node, f"access to {node.attr} is refused — it is a "
                               "standard sandbox-escape / object-graph "
                               "primitive with no use in a domain tool (§3)")
        base = node.value
        if isinstance(base, ast.Name) and base.id in self._io_names:
            if node.attr not in _IO_IN_MEMORY:
                self._refuse(node, f"io.{node.attr} is refused: of io a tool uses only its in-memory StringIO and BytesIO; "
                                   "file access goes through open() with a literal path under a declared reads/writes "
                                   "dir")
            self._io_bases.add(id(base))
        if isinstance(base, ast.Name):
            mod = self._bound_module.get(base.id)
            if mod == "os" and node.attr in _OS_SENSITIVE_ATTRS:
                self._refuse(node, f"os.{node.attr} is refused (process / exec "
                                   "/ env surface; env-fishing is the classic "
                                   "exfil pattern — secrets are resolved refs "
                                   "only, §3)")
            if mod in _ALWAYS_FORBIDDEN_MODULES:
                self._refuse(node, f"{mod}.{node.attr} is refused — {mod!r} is "
                                   "a forbidden module (§3)")
            if mod == "sys" and node.attr in _SYS_REFUSED:
                self._refuse(node, f"sys.{node.attr} is refused — a tool or its "
                                   "tests may not end the process or read the "
                                   "stack; return or raise instead (B3-01)")
        self.generic_visit(node)

    @staticmethod
    def _plain_format(value: ast.AST) -> bool:
        """A literal format string whose fields, and the fields nested in a field's spec (`'{0:{1}}'`), are only empty,
        numbered or named: never `x.attr` or `x[key]`."""
        import string

        def plain(text: str, depth: int) -> bool:
            try:
                parts = list(string.Formatter().parse(text))
            except ValueError:
                return False
            for _, field, spec, _ in parts:
                if field is not None and ("." in field or "[" in field):
                    return False
                if spec and "{" in spec and (depth > 0 or not plain(spec, depth + 1)):
                    return False
            return True
        return isinstance(value, ast.Constant) and isinstance(value.value, str) and plain(value.value, 0)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        # recheck (review 4, R1): a metaclass's instance check let a class pattern read any attribute by a made-up name
        if any(keyword.arg == "metaclass" for keyword in node.keywords):
            self._refuse(node, "a metaclass is refused — a tool's classes are plain classes")
        self.generic_visit(node)

    def visit_MatchClass(self, node: ast.MatchClass) -> None:
        # a class pattern's keywords are attribute names written as strings: `case object(__globals__=g)` reads one
        for name in node.kwd_attrs:
            if name.startswith("_") or name.startswith(_FRAME_PREFIXES):
                self._refuse(node, f"a class pattern on {name} is refused — it reads an attribute a tool may not use "
                                   "")
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if node.id in self._io_names and id(node) not in self._io_bases:
            self._refuse(node, f"the module io is used as a value here ({node.id}); call io.StringIO(...) or "
                               "io.BytesIO(...) directly")
        if node.id == "type":   # Say what to write instead, an honest tool meets this one
            self._refuse(node, "type is refused wherever it appears — it can build a class that reads attributes by a "
                               "string; check a value's type with isinstance(value, int) instead")
        elif node.id in _INDIRECTION_NAMES:
            self._refuse(node, f"{node.id} is refused wherever it appears — it reaches attributes or namespaces by a "
                               "string")
        if node.id.startswith("__"):
            self._refuse(node, f"{node.id} is refused — a tool or its tests may not use a dunder name such as "
                               "__builtins__")
        if node.id in _FRAME_NAMES:
            self._refuse(node, f"{node.id} is refused — a tool or its tests "
                               "may not read the process or the stack (B3-01)")
        if node.id in _EXIT_NAMES and isinstance(node.ctx, ast.Load):
            self._refuse(node, f"{node.id} is refused — a tool or its tests "
                               "may not end the process; return or raise "
                               "instead (B3-01)")

    # -- subscript: __builtins__['x'], globals()['x'] ---------------------- #
    def visit_Subscript(self, node: ast.Subscript) -> None:
        val = node.value
        if isinstance(val, ast.Name) and val.id in ("__builtins__",):
            self._refuse(node, "subscripting __builtins__ is refused "
                               "(sandbox-escape primitive, §3)")
        self.generic_visit(node)

    # -- calls -------------------------------------------------------------- #
    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if any(k.arg == "capture_locals" for k in node.keywords):
            self._refuse(node, "capture_locals= is refused — it copies the "
                               "locals of the stack's frames (B3-01)")
        if isinstance(func, ast.Name):
            if func.id in _FORBIDDEN_CALLS:
                self._refuse(node, f"{func.id}() is refused (dynamic code "
                                   "execution / attribute indirection / import, "
                                   "§3)")
            if func.id in self._open_aliases:
                self._check_open(node)
            # a bare call to a name bound to a forbidden module member
            # (`from os import system; system(...)`).
            mod = self._bound_module.get(func.id)
            if mod in _ALWAYS_FORBIDDEN_MODULES or \
                    (mod == "os" and func.id in _OS_SENSITIVE_ATTRS):
                self._refuse(node, f"{func.id}() resolves to {mod!r} — a "
                                   "forbidden surface (§3)")
        if isinstance(func, ast.Attribute):
            if func.attr in _EXECUTE_METHODS and node.args:
                self._check_sql_arg(node.args[0])
            # <forbidden-module>.<call>() e.g. importlib.import_module(...)
            if isinstance(func.value, ast.Name):
                mod = self._bound_module.get(func.value.id)
                if mod in _ALWAYS_FORBIDDEN_MODULES:
                    self._refuse(node, f"{mod}.{func.attr}() is refused — "
                                       f"{mod!r} is a forbidden module (§3)")
        self.generic_visit(node)

    def _check_open(self, node: ast.Call) -> None:
        declared = tuple(self.m.reads) + tuple(self.m.writes)
        # path may be positional OR the `file=`/`name=` keyword.
        arg = node.args[0] if node.args else next(
            (k.value for k in node.keywords if k.arg in ("file", "name")), None)
        if arg is None:
            self._refuse(node, "open() with no literal path is refused — use a "
                               "literal path under a declared reads/writes dir")
        folded = _fold_str(arg)
        if folded is None:
            self._refuse(node, "open() with a non-literal path is refused — the "
                               "static checker cannot prove containment; use a "
                               "literal path under a declared reads/writes dir")
        # Containment must be traversal-safe: `resources/../status.json` starts
        # with `resources/` but escapes to an engine-owned file (two-agent
        # review 2026-07-10, HIGH). Reject absolute paths, drive letters, and
        # any `..` component, THEN normalize before the prefix check.
        norm = folded.replace("\\", "/")
        if norm.startswith("/") or _WIN_DRIVE.match(norm) \
                or ".." in norm.split("/"):
            self._refuse(node, f"open({folded!r}) is refused — an absolute path "
                               "or a '..' traversal cannot be proven contained; "
                               "use a plain relative path under a declared dir")
        norm = posixpath.normpath(norm)
        under = [p.rstrip("/") for p in declared
                 if norm == p.rstrip("/") or norm.startswith(p.rstrip("/") + "/")]
        if not under:
            self._refuse(node, f"open({folded!r}) is outside the declared "
                               f"reads/writes {list(declared)} — declare the "
                               "workspace path in the manifest (§2/§3)")
        self.open_paths.append((norm, max(under, key=len)))

    # -- SQL: bound parameters only; SELECT-only re-check (§7.3) ------------ #
    def _check_sql_arg(self, arg: ast.AST) -> None:
        folded = _fold_str(arg)
        if folded is not None and not isinstance(arg, ast.JoinedStr):
            # a fully-constant SQL string: re-check SELECT-only (§7.3 says the
            # static layer re-performs this, not just the runtime).
            if _SQL_RE.search(folded) and not _SELECT_ONLY_STATIC.match(folded):
                self._refuse(arg, "a non-SELECT statement in a scaffolded query "
                                  "is refused — DB tools are read-only in v1 "
                                  "(SELECT/WITH only, VAULT-AND-CONNECTORS §7)")
            return
        # anything not fully constant reaching execute() is string-built SQL.
        self._refuse(arg, "SQL passed to execute() must be a constant string "
                          "with bound parameters (execute(sql, params)); a "
                          "name / f-string / concatenation / .format / .join "
                          "is refused (VAULT-AND-CONNECTORS §7.3)")

    # -- credential-shaped literals (folded before scanning) ---------------- #
    def _scan_credential(self, node: ast.AST) -> None:
        folded = _fold_str(node)
        if folded is None:
            return
        if _VERDICT_MARKER in folded:
            self._refuse(node, f"the text {_VERDICT_MARKER!r} is refused — it "
                               "is the test driver's own line, and only the "
                               "driver prints it (B3-01)")
        if looks_like_secret(folded):
            self._refuse(node, "a credential-shaped string literal is "
                               "refused — secrets are vault refs, never "
                               "embedded in code, even split across "
                               "fragments (§3)")

    def visit_Constant(self, node: ast.Constant) -> None:
        self._scan_credential(node)
        self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        # scan the folded concatenation (catches 'AK'+'IA...'); the SQL
        # execute-arg path is handled at the call site above.
        self._scan_credential(node)
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        # `o = open` aliases the builtin — track it so o(...) is guarded too.
        if isinstance(node.value, ast.Name) and \
                node.value.id in self._open_aliases:
            for t in node.targets:
                if isinstance(t, ast.Name):
                    self._open_aliases.add(t.id)
        # `o = os` / `sp = subprocess` re-binds a module → carry the taint.
        if isinstance(node.value, ast.Name) and \
                node.value.id in self._bound_module:
            for t in node.targets:
                if isinstance(t, ast.Name):
                    self._bound_module[t.id] = self._bound_module[node.value.id]
        self.generic_visit(node)


# --------------------------------------------------------------------------- #
# §4 — sandbox execution (the LOCKED tier; fail-closed)
# --------------------------------------------------------------------------- #

def sandbox_policy_for(manifest: ScaffoldManifest,
                       *, workspace_host_path: str | None = None
                       ) -> SandboxPolicy:
    """The sandbox policy a scaffolded tool runs under (§4.2). code_mode ⇒
    container tier (locked substrate law); network = the manifest's egress
    allowlist (deny-all default).

    Filesystem: ``workspace_host_path`` (when the caller provisions a real
    sandbox) binds the workspace read-write at ``workdir``; the declared
    ``reads``/``writes`` scope WITHIN it are enforced by the tool runtime +
    the open() static check. Full per-declared-path bind-mount granularity is
    deferred to the P3 sandbox runner (there is no live runner in the
    prototype/local phase to mount into).
    # DECISION-NEEDED: per-declared-path sandbox mounts (finer than
    # workspace-scoped) — see SCAFFOLD-SAFETY §4.2; deferred with the P3
    # hosted sandbox runner (no live runner to mount into yet)."""
    egress = EgressPolicy(
        enabled=bool(manifest.egress),
        allow=frozenset(manifest.egress),
        # No proxy in prototype/local: declaring egress makes the intent
        # explicit, but the sandbox refuses to enable network without an
        # audited proxy (fail-closed — the P3 sandbox runner adds it).
    )
    return SandboxPolicy(tier=SandboxTier.CONTAINER, egress=egress,
                         workspace=workspace_host_path)


def check_test_composition(tests: str, manifest: ScaffoldManifest, code: str | None = None) -> None:
    """§4.3 required-test shape, mechanically enforced: at least two test_*
    functions; a side-effecting tool additionally declares idempotency. Raises
    :class:`ScaffoldError` naming the gap. Structural (AST) — counts test_*
    functions.

    A test of bad input is
    advice in propose_domain_tool's description, no longer a refusal. The old
    check read only a test's NAME or docstring for a refusal word
    (``test_rejects_*``), never what the test does, so it refused honest tests
    and passed a misnamed one alike.

    B3-01: the tests run in the same process as the tool, so the same
    static check (§3) applies to them; before, a tests file could import
    subprocess or end the process. Ported in idea from hermes-agent@0a374d167
    tools/skills_guard.py:scan_skill (every text file of a skill is scanned).

    Given the tool's `code`, the tests may import the functions and classes it defines from the tool by its name."""
    try:
        tree = ast.parse(tests)
    except SyntaxError as exc:
        raise ScaffoldError(f"tool tests do not parse: {exc.msg}") from exc
    static_check(tests, manifest, own=None if code is None else own_names(code))
    tfns = [n for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and n.name.startswith("test_")]
    if len(tfns) < 2:
        raise ScaffoldError(
            "SCAFFOLD-SAFETY §4.3 requires at least two tests (test_* functions); "
            "a case with bad input makes a good second one")
    if manifest.side_effects and "idempot" not in tests.lower():
        raise ScaffoldError(
            "SCAFFOLD-SAFETY §4.3: a side-effecting tool must declare its "
            "idempotency (is it safe to retry? keyed how?) in the tests")


async def run_sandbox_tests(sandbox: Sandbox, store: "WorkspaceStore",
                            ws_id: str, name: str, *,
                            record_infra_failure: bool = False,
                            version: int | None = None) -> dict:
    """Run the tool's brain-authored tests IN the sandbox (§4.3). On all-green
    emit ``sandbox_tests_passed`` (the ONLY setter of ``tools_tested``);
    fail-closed if no real tier is provisioned (RefusingSandbox → no gate).
    Test success is not trust (§4.4) — this gates correctness only."""
    if isinstance(sandbox, RefusingSandbox) or \
            getattr(sandbox, "tier", None) == SandboxTier.NONE:
        return {"ok": False, "error":
                "no sandbox tier provisioned — scaffolded code executes ONLY "
                "in the locked container tier (SCAFFOLD-SAFETY §4.1); the "
                "tools_tested gate stays closed (fail-closed)"}
    version = _current_version(store, ws_id, name) if version is None else version
    refused = _paths_refusal(store, ws_id, name, version)
    if refused is not None:
        return refused                           # G2-sbx-C3: before any write
    code = store.read_file(ws_id, f"tools/{name}/v{version}/tool.py")
    tests = store.read_file(ws_id, f"tools/{name}/v{version}/test_tool.py")
    # A test that imports its tool by the tool's own name gets the module the tests run in (`static_check(own=...)`
    # lets it import only the tool's own functions and classes); `name` is the manifest's checked identifier
    program = (f"{code}\n\n"
               "import sys as _s, types as _t\n"
               f"_m = _t.ModuleType({name!r}); _m.__dict__.update(globals()); _s.modules.setdefault({name!r}, _m)\n\n"
               f"{tests}\n\n"
               "import sys as _s\n"
               "for _n, _f in list(globals().items()):\n"
               "    if _n.startswith('test_') and callable(_f):\n"
               "        _f()\n"
               "print('SANDBOX_TESTS_OK')\n")
    try:
        res = await sandbox.run(["python", "-c", program])
    except Exception as exc:
        if not is_sandbox_error(exc):
            raise
        # infra failure (not a test failure) — no transcript, still recorded
        report_ref = store.write_sandbox_report(ws_id, name, version, {
            "ok": False, "kind": "sandbox_error", "detail": str(exc)})
        if record_infra_failure:
            store.record_event(
                ws_id, "sandbox_tests_failed",
                {"tool": name, "version": version, "report": report_ref})
        return {"ok": False, "error": f"sandbox refused/failed: {exc}"}
    ok = res.exit_code == 0 and "SANDBOX_TESTS_OK" in (res.stdout or "")
    # §4 "transcript attached": persist the run transcript either way so the
    # approval card can show test RESULTS, not just a pass/fail bit (hardening
    # 2026-07-11). Engine-owned artifact under tools/{name}/v{N}/.
    report_ref = store.write_sandbox_report(ws_id, name, version, {
        "ok": ok, "exit_code": res.exit_code,
        "stdout": (res.stdout or "")[:8000],
        "stderr": (res.stderr or "")[:8000]})
    if ok:
        event_id = store.record_event(
            ws_id, "sandbox_tests_passed",
            {"tool": name, "version": version, "report": report_ref})
        return {"ok": True, "tool": name, "version": version,
                "event_id": event_id, "report": report_ref}
    # a FAILING run now records its own event (before: nothing, so the
    # tools_tested gate could never show state:failed — hardening 2026-07-11).
    # Still NOT a gate setter — only sandbox_tests_passed sets tools_tested;
    # this records the attempt for the recorder + the UI.
    store.record_event(ws_id, "sandbox_tests_failed",
                       {"tool": name, "version": version, "report": report_ref})
    return {"ok": False, "tool": name, "version": version,
            "report": report_ref,
            "error": _head_tail((res.stderr or res.stdout or "tests failed").strip(), 2000)}


# P58 (sweep 1): a failing test's stderr is a traceback, and its last lines (the assertion and the values) are the ones the brain
# fixes the tool from; the first 2000 characters kept the start of the traceback and lost them.
# Ported from hermes-agent@0a374d167 tools/tool_output_truncate.py:truncate_head_tail (HEAD_RATIO 0.4, truncation_notice),
# with changes: none besides the label.
def _head_tail(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    head = int(max_chars * 0.4)
    tail = max_chars - head
    omitted = len(text) - head - tail
    return (text[:head] + f"\n\n... [TEST OUTPUT TRUNCATED - {omitted:,} chars omitted out of {len(text):,} total] ...\n\n"
            + text[-tail:])


async def run_sandbox_tests_with_runner(
    runner, spec, store: "WorkspaceStore", ws_id: str, name: str, *,
    version: int,
) -> dict:
    """Provision one trusted runner spec, then reuse the Sandbox seam."""
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ScaffoldError("sandbox test version must be a positive integer")
    # Validate every engine-owned input before reserving the durable run_id.
    store.read_file(ws_id, f"tools/{name}/v{version}/tool.py")
    store.read_file(ws_id, f"tools/{name}/v{version}/test_tool.py")
    refused = _paths_refusal(store, ws_id, name, version)
    if refused is not None:
        return refused                           # G2-sbx-C3: before provisioning
    try:
        sandbox = await runner.provision(spec)
    except Exception as exc:
        if not is_sandbox_error(exc):
            raise
        report_ref = store.write_sandbox_report(ws_id, name, version, {
            "ok": False, "kind": "sandbox_provision_error",
            "detail": str(exc)})
        store.record_event(
            ws_id, "sandbox_tests_failed",
            {"tool": name, "version": version, "report": report_ref})
        return {"ok": False, "error": f"sandbox refused/failed: {exc}",
                "report": report_ref}
    return await run_sandbox_tests(
        sandbox, store, ws_id, name, record_infra_failure=True,
        version=version)


# --------------------------------------------------------------------------- #
# G2-sbx-C3 (pass 4, open item 4) — the scaffold resolves its paths
# --------------------------------------------------------------------------- #

def _check_resolved(store: "WorkspaceStore", ws_id: str, rel: str,
                    declared: str) -> None:
    """The draft write's resolved-path check (``skills._write_draft_file``),
    applied to a scaffold path (pass 4, the owner's yes 2026-10-04;
    sandboxing_guardrails, ring0/sandboxing_guardrails_symlink_escape, pack
    b14 ``51999a6618cdbbb2``). ``declared`` is the folder the path is allowed
    in (``tools`` for the tool's own files, a manifest reads/writes dir for an
    open() path). Refused, naming ``rel``: a declared folder that is itself a
    link or junction, a path whose link-resolved target leaves that folder
    (even into another workspace folder) and a final component that is a
    symlink. The workspace store's own check stops only escapes from the
    workspace; this one keeps every byte inside the folder the request named."""
    root_real = Path(os.path.realpath(store._find(ws_id)))
    canonical = root_real.joinpath(*declared.split("/"))
    here = Path(os.path.realpath(canonical))
    if os.path.normcase(str(here)) != os.path.normcase(str(canonical)):
        raise ScaffoldError(
            f"{rel} does not resolve inside {declared}/ — {declared}/ is a link "
            "or junction; a scaffold path never goes through one — remove the "
            "link and retry (G2-sbx-C3)")
    target = root_real.joinpath(*rel.split("/"))
    try:
        resolve_within(canonical, target)
    except SandboxError:
        raise ScaffoldError(
            f"{rel} resolves outside {declared}/ through a link — a scaffold "
            "path never goes through one; remove the link and retry "
            "(G2-sbx-C3)") from None
    if target.is_symlink():
        raise ScaffoldError(
            f"{rel} is a link; a scaffold path is never one — remove the link "
            "and retry (G2-sbx-C3)")


def _check_tool_paths(store: "WorkspaceStore", ws_id: str, name: str,
                      version: int, code: str,
                      manifest: ScaffoldManifest) -> None:
    """Every path a scaffold or sandbox test touches, resolved (G2-sbx-C3):
    the version folder and its files under ``tools/``, then each literal
    open() path under its declared dir."""
    base = f"tools/{name}/v{version}"
    for rel in (f"tools/{name}", base, f"{base}/tool.py", f"{base}/test_tool.py",
                f"{base}/manifest.json"):
        _check_resolved(store, ws_id, rel, "tools")
    for rel, declared in _open_paths(code, manifest):
        _check_resolved(store, ws_id, rel, declared)


# --------------------------------------------------------------------------- #
# §1/§6 — scaffold (write) + register (engine record)
# --------------------------------------------------------------------------- #

def scaffold_tool(store: "WorkspaceStore", ws_id: str, name: str, code: str,
                  tests: str, manifest_dict: dict) -> dict:
    """The brain's scaffold step (§1): validate the manifest, run static
    checks, and write the immutable version files under ``tools/{name}/v{N}/``
    (TOOLS authority). Nothing runs and nothing registers here — a red static
    check stops the pipeline with the fix (the brain revises and re-enters).
    Re-scaffold of an existing tool = a NEW version → new diff → new approval
    (§1); older version files are never touched (SC7)."""
    manifest = ScaffoldManifest.from_dict(manifest_dict)
    if manifest.name != name:
        raise ScaffoldError(
            f"manifest name {manifest.name!r} != tool {name!r}")
    static_check(code, manifest)                 # §3 — before any write
    check_test_composition(tests, manifest, code)   # §4.3 — happy+refusal shape
    version = manifest.version
    base = f"tools/{name}/v{version}"
    _check_tool_paths(store, ws_id, name, version, code, manifest)  # G2-sbx-C3
    existing = _all_versions(store, ws_id, name)
    if version in existing:
        raise ScaffoldError(
            f"tool {name!r} v{version} already scaffolded — re-scaffold uses "
            f"the NEXT version (current max v{max(existing)}); versions are "
            "immutable once written (§1)")
    store.write_file(ws_id, f"{base}/tool.py", code, "tools")
    store.write_file(ws_id, f"{base}/test_tool.py", tests, "tools")
    store.write_file(ws_id, f"{base}/manifest.json",
                     json.dumps(manifest.to_dict(), indent=2), "tools")
    # The approval hash binds manifest+code+tests — this is the subject_ref the
    # user confirms (§5). manifest_hash is retained for the capability card.
    return {"name": name, "version": version,
            "manifest_hash": manifest_hash(manifest),
            "approval_hash": approval_hash(store, ws_id, name, version)}


def register_tool(store: "WorkspaceStore", ws_id: str, name: str, *,
                  vault) -> dict:
    """Engine registration (§6). REFUSES unless ALL hold for THIS version:

    * a ``sandbox_tests_passed`` event exists for (name, version) — the
      ``tools_tested`` gate must be earned, not skipped (§1, adversarial
      review 2026-07-10);
    * a real ``user_confirmed{subject: tool}`` event exists whose
      ``subject_ref`` is the approval hash over the manifest AND the code AND
      the tests the user reviewed (§5, hard-rule 1: the brain cannot emit it;
      hard-rule 2: it binds to the exact content, code included) — matched by
      HASH, not "the latest tool confirmation" (so approving tool B never
      authorizes tool A);
    * ``vault`` is provided (not optional): every declared ref is cross-checked
      to belong to THIS workspace, so the resolver allowlist can never point at
      a phantom or another workspace's ref (§3.3).

    Writes the registry record: approval hash, ``side_effects`` →
    ``needs_permission`` wiring, declared refs (the vault resolver's per-tool
    allowlist), egress, approval event id. Idempotent per (name, version)."""
    version = _current_version(store, ws_id, name)
    manifest = ScaffoldManifest.from_dict(json.loads(
        store.read_file(ws_id, f"tools/{name}/v{version}/manifest.json")))
    if not _sandbox_tests_passed_for(store, ws_id, name, version):
        raise ScaffoldError(
            f"tool {name!r} v{version} has no sandbox_tests_passed event — it "
            "cannot be registered before its tests pass in the sandbox "
            "(SCAFFOLD-SAFETY §1; the tools_tested gate is earned, not skipped)")
    want = approval_hash(store, ws_id, name, version)
    event_id = _matching_tool_confirm_event(store, ws_id, want)
    if event_id is None:
        raise ScaffoldError(
            f"tool {name!r} v{version} cannot be registered: no "
            "user_confirmed{subject: tool} event binds the CURRENT manifest + "
            "code + tests (hash " + want + "). Either it was never approved "
            "(the approval is the user's — the brain cannot emit it, "
            "hard-rule 1), or the code changed since approval (re-present the "
            "capability card + diff and confirm — hard-rule 2).")
    from brain.ext.vault import parse_ref
    known = {s["ref"] for s in vault.list_secrets(ws_id)}
    for ref in manifest.secret_refs:
        ws_of, _ = parse_ref(ref)                 # grammar + workspace scope
        if ws_of != ws_id or ref not in known:
            raise ScaffoldError(
                f"tool declares {ref} which is not a secret of this "
                "workspace — store it in the vault first (§3.3/§6)")
    registry = _registry(store, ws_id)
    registry[name] = {
        "name": name, "version": version, "approval_hash": want,
        "manifest_hash": manifest_hash(manifest),
        "side_effects": manifest.side_effects,
        "needs_permission": manifest.side_effects,   # side-effecting ⇒ gated
        "secret_refs": list(manifest.secret_refs),   # resolver allowlist (§3.3)
        "egress": list(manifest.egress),             # sandbox network policy
        "purpose": manifest.purpose,
        "approval_event_id": event_id,
        "revoked": False,
    }
    store.write_tool_registry(ws_id, registry)
    return registry[name]


def list_scaffolded(store: "WorkspaceStore", ws_id: str) -> list[dict]:
    """Read-only projection of the review lane for the approval-card UI
    (SCAFFOLD-SAFETY §5): each scaffolded tool's LATEST version with the exact
    content the user reviews (manifest + code + tests), the ``approval_hash``
    that content binds to, and the lifecycle truth — ``tests_passed``
    (a ``sandbox_tests_passed`` event for this version, §4), ``approved``
    (a ``user_confirmed{subject: tool}`` event matching THIS hash, §5), and
    ``registered`` (a live registry record for this version, §6).

    Content and hash come from ONE read pass, so what the client renders is
    exactly what its confirmation's ``subject_ref`` binds to (hard-rule 2);
    if the files change after this snapshot, the stale hash simply matches
    nothing at confirm/register time."""
    from brain.ext.workspace import WorkspaceError
    try:
        base = store._resolve(ws_id, "tools")
    except WorkspaceError:
        return []
    if not base.is_dir():
        return []
    registry = _registry(store, ws_id)
    native = 'scaffold_registry' in store.status(ws_id)
    out: list[dict] = []
    for d in sorted(base.iterdir()):
        if not d.is_dir():
            continue
        name = d.name
        versions = _all_versions(store, ws_id, name)
        if not versions:
            continue
        version = max(versions)
        rel = f"tools/{name}/v{version}"
        try:
            manifest = json.loads(
                store.read_file(ws_id, f"{rel}/manifest.json"))
            code = store.read_file(ws_id, f"{rel}/tool.py")
            tests = store.read_file(ws_id, f"{rel}/test_tool.py")
        except (WorkspaceError, json.JSONDecodeError):
            continue   # half-written version dir — not reviewable yet
        # versions are immutable once written (§1/SC7) — a snapshot only
        # goes stale when a NEW version lands, and then its hash matches
        # nothing.
        want = approval_hash(store, ws_id, name, version)
        rec = registry.get(name)
        # §5: the approval card shows THE CODE DIFF on a re-scaffold
        # (v(N-1)→v(N)) — engine-computed here, rendered verbatim by the UI
        # (ratchet 2026-07-11: the card shipped without it).
        code_diff = None
        prev = max((v for v in versions if v < version), default=None)
        if prev is not None:
            import difflib
            try:
                old = store.read_file(
                    ws_id, f"tools/{name}/v{prev}/tool.py")
                code_diff = "".join(difflib.unified_diff(
                    old.splitlines(keepends=True),
                    code.splitlines(keepends=True),
                    fromfile=f"v{prev}/tool.py", tofile=f"v{version}/tool.py"))
            except WorkspaceError:
                code_diff = None   # prior version unreadable — no diff shown
        out.append({
            "name": name, "version": version, "versions": sorted(versions),
            "manifest": manifest, "code": code, "tests": tests,
            "code_diff": code_diff,
            "approval_hash": want,
            "tests_passed": _sandbox_tests_passed_for(
                store, ws_id, name, version),
            # §4 "transcript attached": the card shows test RESULTS, not just a
            # pass/fail bit (hardening 2026-07-11)
            "sandbox_report": store.sandbox_report(ws_id, name, version),
            "approved": (rec is not None and rec.get('approval_id') is not None
                         and rec.get('approval_hash') == want and not rec.get('revoked'))
                        or (not native and _matching_tool_confirm_event(store, ws_id, want) is not None),
            # W7b: a passing test the engine counted registers the tool as its module, with no approval
            "registered": (rec is not None and not rec.get("revoked")
                           and rec.get("version") == version)
                          or _registered_module(store, ws_id, name, version) is not None,
        })
    return out


# --------------------------------------------------------------------------- #
# internals
# --------------------------------------------------------------------------- #

def _all_versions(store: "WorkspaceStore", ws_id: str, name: str) -> set[int]:
    from brain.ext.workspace import WorkspaceError
    out: set[int] = set()
    try:
        base = store._resolve(ws_id, f"tools/{name}")
    except WorkspaceError:
        return out
    if base.is_dir():
        for d in base.iterdir():
            if d.is_dir() and d.name.startswith("v") and d.name[1:].isdigit():
                out.add(int(d.name[1:]))
    return out


def _paths_refusal(store: "WorkspaceStore", ws_id: str, name: str,
                   version: int) -> dict | None:
    """Re-check the scaffold's paths at sandbox-test time (G2-sbx-C3): a link
    made after the scaffold stops the test before the code runs and before
    any report is written; the refusal is recorded as a failed attempt.
    ``None`` = the paths are clean."""
    from brain.ext.workspace import WorkspaceError
    try:
        _check_resolved(store, ws_id, f"tools/{name}/v{version}", "tools")
        manifest = ScaffoldManifest.from_dict(json.loads(store.read_file(
            ws_id, f"tools/{name}/v{version}/manifest.json")))
        code = store.read_file(ws_id, f"tools/{name}/v{version}/tool.py")
        _check_tool_paths(store, ws_id, name, version, code, manifest)
    except (ScaffoldError, WorkspaceError) as exc:
        error = f"sandbox test refused: {exc}"
        # recorded (the refusal is a failed attempt, never a pass); the event
        # lives in events.jsonl, outside the folder the link redirected
        store.record_event(ws_id, "sandbox_tests_failed",
                           {"tool": name, "version": version, "refused": error})
        return {"ok": False, "tool": name, "version": version, "error": error}
    return None


def _current_version(store: "WorkspaceStore", ws_id: str, name: str) -> int:
    versions = _all_versions(store, ws_id, name)
    if not versions:
        raise ScaffoldError(f"no scaffolded tool {name!r} — scaffold it first")
    return max(versions)


def _registry(store: "WorkspaceStore", ws_id: str) -> dict:
    return store._tool_registry(ws_id)


def _events(store: "WorkspaceStore", ws_id: str):
    p = store._find(ws_id) / "events.jsonl"
    if not p.is_file():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            yield json.loads(line)


def _matching_tool_confirm_event(store: "WorkspaceStore", ws_id: str,
                                 want_hash: str) -> str | None:
    """The event id of a user_confirmed{subject: tool} whose subject_ref is
    EXACTLY ``want_hash`` — matched by content, never "the latest" (so tool
    B's approval cannot authorize tool A, and swapped code fails to match)."""
    for e in _events(store, ws_id):
        if e.get("type") == "user_confirmed" and e.get("subject") == "tool" \
                and (e.get("payload") or {}).get("subject_ref") == want_hash:
            return e.get("event_id")
    return None


def _registered_module(store: "WorkspaceStore", ws_id: str, name: str,
                       version: int) -> str | None:
    """W7b: the module the latest test of (name, version) registered, when that test passed on the current files."""
    if not _sandbox_tests_passed_for(store, ws_id, name, version):
        return None
    for e in reversed(list(_events(store, ws_id))):
        p = e.get("payload") or {}
        if p.get('tool') == name and p.get('version') == version and e.get('type') == 'sandbox_tests_passed':
            module = p.get('module')
            return module if isinstance(module, str) and module.startswith('agentogami_tool_') else None
    return None


def _sandbox_tests_passed_for(store: "WorkspaceStore", ws_id: str, name: str,
                              version: int) -> bool:
    for e in reversed(list(_events(store, ws_id))):
        p = e.get("payload") or {}
        if p.get('tool') != name or p.get('version') != version:
            continue
        if e.get('type') in {'sandbox_tests_started','sandbox_tests_failed'}:
            return False
        if e.get('type') == 'sandbox_tests_passed':
            if p.get('op_id') is None:
                return True  # retained legacy reports until their accepted retirement
            expected = p.get('snapshot')
            if not isinstance(expected,dict) or set(expected) != {'manifest.json','tool.py','test_tool.py'}:
                return False
            try:
                base = f'tools/{name}/v{version}'
                for relative, digest in expected.items():
                    _check_resolved(store,ws_id,base+'/'+relative,'tools')
                    if hashlib.sha256((store._find(ws_id)/base/relative).read_bytes()).hexdigest() != digest:
                        return False
                return True
            except (OSError,KeyError,ScaffoldError):
                return False
    return False
