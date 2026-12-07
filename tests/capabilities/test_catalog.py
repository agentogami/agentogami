"""T04.01: the capability catalog, and the loader that imports a capability by id (work item 04.01; spec 04
README "Rules every capability follows" R1, R2 and R10, "Contracts" (the Catalog row); design section 1 row 20
L90, section 2 L147-166, section 5 L491-494, section 10.3 L1052).

- `test_catalog_is_static_and_typed`: `agentogami/capabilities/catalog.py` is a read-only literal map of
  `id -> "module:Descriptor"` strings, built without importing any capability (its AST holds a literal, no call
  but the read-only wrapper, no comprehension, no import of a capability); the shipped catalog is empty in stage
  2; and the loader proves the shape on a fake map: each entry resolves to a `CapabilityDescriptor` whose `id` is
  its key.
- `test_capability_not_imported_unless_enabled`: in a fresh interpreter, importing the catalog, compose and the
  host's wiring imports no capability module, and loading a catalog of two entries with one enabled imports
  only that one's module. Pattern from hermes-agent@0a374d167
  tests/hermes_cli/test_lazy_command_exports.py:test_importing_main_does_not_import_command_modules (L18: a fresh
  interpreter imports the entry point and reads `sys.modules` for the modules that must not be there), with
  changes: the modules are capability modules, and the same process then loads one by id and reads again.
- `test_disabled_capability_resolves_nothing`: a catalog entry that the spec does not enable is never imported,
  its module-level code never runs, its `build` is never called (R2).
- `test_loader_refuses_*`: an id the catalog does not know, a module that does not import, a missing
  attribute, an object that is not a descriptor and an `id` that differs from its key are each a refusal that
  names the id (R10); never a skip, and a refusal never quotes the import error's text.

The fakes are `agentogami/testing/fakes/capability*.py`. Host wiring is in `test_catalog_hosts.py`; the import
rules are in `test_capability_imports.py`.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path
from types import MappingProxyType

import pytest

import agentogami
import agentogami.capabilities.catalog as catalog_module
from agentogami.contracts import CapabilityDescriptor
from agentogami.kernel.compose.capabilities import CapabilityRefused, load_capabilities, load_capability
from agentogami.testing.fakes import capability as fakes

REPO = Path(__file__).resolve().parents[2]
CATALOG_FILE = REPO / "agentogami" / "capabilities" / "catalog.py"
ALPHA = "agentogami.testing.fakes.capability_alpha"
BETA = "agentogami.testing.fakes.capability_beta"
FAKE_CATALOG = {"fake-alpha": f"{ALPHA}:descriptor", "fake-beta": f"{BETA}:descriptor"}

# What a catalog entry looks like in the shipped file: a descriptor module of a capability package, then the
# attribute that holds the descriptor (spec 04 README R1: `descriptor.py` holds the descriptor).
_ENTRY = re.compile(r"^agentogami\.capabilities\.[A-Za-z_]\w*\.descriptor:[A-Za-z_]\w*$")
# The only modules the catalog file imports: nothing that could load a capability.
_CATALOG_IMPORTS = frozenset({"__future__", "collections.abc", "types", "typing"})


@pytest.fixture(autouse=True)
def _fresh_fakes():
    """The fakes' modules out of `sys.modules` and their records empty, before and after each test, so a test
    sees what its own load imported."""

    def clean() -> None:
        for name in (ALPHA, BETA):
            sys.modules.pop(name, None)
        fakes.IMPORTED.clear()
        fakes.BUILT.clear()

    clean()
    yield
    clean()


def catalog_file_problems(source: str) -> list[str]:
    """What is wrong with the source of a catalog file: it is a literal of `id -> "module:Descriptor"` strings,
    behind one read-only wrapper, and it imports and calls nothing else."""
    tree = ast.parse(source)
    problems: list[str] = []
    literals = [
        node for node in tree.body
        if isinstance(node, (ast.Assign, ast.AnnAssign))
        and "CATALOG" in {t.id for t in (node.targets if isinstance(node, ast.Assign) else [node.target])
                          if isinstance(t, ast.Name)}
    ]
    if len(literals) != 1 or literals[0].value is None:
        return ["the file assigns CATALOG exactly once"]
    value = literals[0].value
    wrapper = (
        isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "MappingProxyType"
        and len(value.args) == 1 and not value.keywords and isinstance(value.args[0], ast.Dict)
    )
    if not wrapper:
        return ["CATALOG is MappingProxyType({...}) around a dict literal"]
    assert isinstance(value, ast.Call)
    entries = value.args[0]
    assert isinstance(entries, ast.Dict)
    for key, entry in zip(entries.keys, entries.values):
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
            problems.append("a key is not a string literal (a splat, a name or a call)")
        elif not (isinstance(entry, ast.Constant) and isinstance(entry.value, str)):
            problems.append(f"{key.value}: the entry is not a string literal")
        elif not _ENTRY.match(entry.value):
            problems.append(f"{key.value}: {entry.value!r} is not agentogami.capabilities.<id>.descriptor:<Name>")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and node is not value:
            problems.append(f"line {node.lineno}: a call")
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.JoinedStr)):
            problems.append(f"line {node.lineno}: a comprehension or an f-string")
        elif isinstance(node, ast.Import):
            problems += [f"line {node.lineno}: imports {a.name}" for a in node.names if a.name not in _CATALOG_IMPORTS]
        elif isinstance(node, ast.ImportFrom) and (node.level or node.module not in _CATALOG_IMPORTS):
            problems.append(f"line {node.lineno}: imports from {node.module}")
    return problems


def test_catalog_is_static_and_typed() -> None:
    catalog = catalog_module.CATALOG
    # The shipped catalog: read-only, strings only; 04.41 adds governed tasks.
    assert type(catalog) is MappingProxyType
    assert dict(catalog) == {"deep_search": "agentogami.capabilities.deep_search.descriptor:descriptor",
                             "delegation": "agentogami.capabilities.delegation.descriptor:descriptor",
                             "tasks": "agentogami.capabilities.tasks.descriptor:descriptor",
                             "trg": "agentogami.capabilities.trg.descriptor:descriptor",
                             "exec": "agentogami.capabilities.exec.descriptor:descriptor",
                             "retrieval": "agentogami.capabilities.retrieval.descriptor:descriptor",
                             "knowledge": "agentogami.capabilities.knowledge.descriptor:descriptor",
                            "web": "agentogami.capabilities.web.descriptor:descriptor",
                            "memory": "agentogami.capabilities.memory.descriptor:descriptor",
                             "woocommerce": "agentogami.capabilities.woocommerce.descriptor:descriptor",
                                 "ver": "agentogami.capabilities.ver.descriptor:descriptor",
                                 "quality": "agentogami.capabilities.quality.descriptor:descriptor",
                                 "code_sandbox": "agentogami.capabilities.code_sandbox.descriptor:descriptor",
                                 "email": "agentogami.capabilities.email.descriptor:descriptor",
                                 "handoff": "agentogami.capabilities.handoff.descriptor:descriptor"}
    assert all(isinstance(k, str) and isinstance(v, str) for k, v in catalog.items())
    with pytest.raises(TypeError):
        catalog["x"] = "agentogami.capabilities.x.descriptor:Descriptor"  # type: ignore[index]
    # Built from its source alone: a literal, no capability imported.
    assert catalog_file_problems(CATALOG_FILE.read_text(encoding="utf-8")) == []

    # The check bites. The first is a good file with entries (the shipped one has none to look at).
    good = (
        "from types import MappingProxyType\n"
        "CATALOG = MappingProxyType({'alpha': 'agentogami.capabilities.alpha.descriptor:Descriptor'})\n"
    )
    assert catalog_file_problems(good) == []
    planted = {
        "a call": "CATALOG = MappingProxyType({'a': 'agentogami.capabilities.a.descriptor:D', **dict(b='c')})\n",
        "a comprehension": "CATALOG = MappingProxyType({i: 'agentogami.capabilities.a.descriptor:D' for i in 'ab'})\n",
        "an f-string": "x = 'a'\nCATALOG = MappingProxyType({'a': f'agentogami.capabilities.{x}.descriptor:D'})\n",
        "a splat": "CATALOG = MappingProxyType({**OTHER})\n",
        "a plain dict": "CATALOG = {'a': 'agentogami.capabilities.a.descriptor:D'}\n",
        "a key that is a name": "CATALOG = MappingProxyType({ID: 'agentogami.capabilities.a.descriptor:D'})\n",
        "an entry with no attribute": "CATALOG = MappingProxyType({'a': 'agentogami.capabilities.a.descriptor'})\n",
        "an entry outside capabilities": "CATALOG = MappingProxyType({'a': 'other.pkg.descriptor:D'})\n",
        "an adapter, not a descriptor": "CATALOG = MappingProxyType({'a': 'agentogami.capabilities.a.adapter:D'})\n",
        "an import of a capability": (
            "import agentogami.capabilities.alpha.descriptor\n"
            "CATALOG = MappingProxyType({'a': 'agentogami.capabilities.a.descriptor:D'})\n"
        ),
        "a second assignment": "CATALOG = MappingProxyType({})\nCATALOG = MappingProxyType({})\n",
    }
    for what, source in planted.items():
        assert catalog_file_problems(source), f"the check let through {what}"

    # The loader proves the shape on a fake map (none ships): every entry resolves to a descriptor
    # whose id is its key, and `provides` and the rest are the descriptor's own.
    loaded = load_capabilities(FAKE_CATALOG, FAKE_CATALOG)
    assert list(loaded) == ["fake-alpha", "fake-beta"]
    for capability_id, descriptor in loaded.items():
        assert isinstance(descriptor, CapabilityDescriptor)
        assert descriptor.id == capability_id


def _run_fresh(code: str) -> dict[str, object]:
    """`code` in a fresh interpreter that starts in the folder of the `agentogami` this process imported (the
    pattern of tests/test_api_surface.py), and the JSON it prints."""
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(agentogami.__file__).resolve().parent.parent,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert isinstance(report, dict)
    return report


def test_capability_not_imported_unless_enabled() -> None:
    """A fresh interpreter, because this process has imported the fakes. Importing the catalog, compose and the
    host's wiring loads no capability; loading a two-entry catalog with one id enabled loads that one."""
    code = (
        "import json, sys\n"
        "import agentogami.capabilities.catalog\n"
        "import agentogami.kernel.compose\n"
        "import agentogami.hosts.wiring\n"
        f"fakes = ({ALPHA!r}, {BETA!r})\n"
        "capabilities = lambda: sorted(m for m in sys.modules if m.startswith('agentogami.capabilities.'))\n"
        "before = {'fakes': [m for m in fakes if m in sys.modules], 'capabilities': capabilities()}\n"
        "from agentogami.kernel.compose.capabilities import load_capabilities\n"
        f"catalog = {FAKE_CATALOG!r}\n"
        "loaded = load_capabilities(catalog, ['fake-alpha'])\n"
        "print(json.dumps({'before': before, 'loaded': sorted(loaded),\n"
        "                  'after': [m for m in fakes if m in sys.modules],\n"
        "                  'wiring_reached_the_catalog': 'agentogami.capabilities.catalog' in sys.modules}))\n"
    )
    report = _run_fresh(code)
    assert report["before"] == {"fakes": [], "capabilities": ["agentogami.capabilities.catalog"]}, report
    assert report["wiring_reached_the_catalog"] is True
    assert report["loaded"] == ["fake-alpha"]
    assert report["after"] == [ALPHA], "only the enabled capability's module is imported"


def test_disabled_capability_resolves_nothing() -> None:
    """R2: a capability the spec does not enable contributes nothing and runs none of its code. The fake's
    module records its own import (`IMPORTED`) and every `build` (`BUILT`), which stand for the secrets,
    connections and infrastructure a real capability would resolve there."""
    catalog = FAKE_CATALOG
    enabled = ["fake-alpha"]  # `fake-beta` is in the catalog, and the spec leaves it out

    loaded = load_capabilities(catalog, enabled)

    assert list(loaded) == ["fake-alpha"]
    assert fakes.IMPORTED == [ALPHA]
    assert BETA not in sys.modules
    assert fakes.BUILT == [], "loading a descriptor does not build it: compose does, with its BuildContext"

    # Nothing enabled: nothing is imported, and no code of any capability has run.
    sys.modules.pop(ALPHA)
    fakes.IMPORTED.clear()
    assert load_capabilities(catalog, []) == {}
    assert fakes.IMPORTED == [] and fakes.BUILT == []
    assert ALPHA not in sys.modules and BETA not in sys.modules

    # The loader hands back the same object a repeated load finds (an import is cached), so a second load
    # of an enabled id runs the module's code once.
    first = load_capability(catalog, "fake-alpha")
    assert load_capability(catalog, "fake-alpha") is first
    assert fakes.IMPORTED == [ALPHA]


@pytest.mark.parametrize("with_memory_host", [False, True])
def test_tasks_only_parts_never_import_disabled_memory_in_fresh_process(with_memory_host) -> None:
    from textwrap import dedent

    code = dedent('''
        import importlib.abc
        import json
        import sys
        from pathlib import Path

        attempted = []
        class RefuseDisabledMemory(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname == "agentogami.capabilities.memory" or fullname.startswith("agentogami.capabilities.memory."):
                    attempted.append(fullname)
                    raise AssertionError("tasks-only assembly imported disabled memory")

        sys.meta_path.insert(0, RefuseDisabledMemory())
        from agentogami.capabilities.catalog import CATALOG
        from agentogami.kernel.compose.capabilities import check_capabilities
        from agentogami.kernel.compose.parts import build_parts
        from agentogami.hosts.task_schema import task_tables
        from agentogami.hosts.task_artifacts import GuardedTaskArtifacts
        from agentogami.kernel.dispatch.namespaces import namespace_context
        from agentogami.kernel.state.namespaces import NamespaceStore
        from agentogami.testing.tasks import fixture_client
        import agentogami
        assert Path(agentogami.__file__).resolve().parent.parent == Path.cwd()
        client = fixture_client()
        assert set(client.spec.capabilities) == {"tasks"}
        checked, failures = check_capabilities(CATALOG, client.spec.capabilities)
        assert not failures and set(checked) == {"tasks"}
        def no_io(*args, **kwargs):
            raise AssertionError("parts construction must perform no store or artifact I/O")
        store = NamespaceStore("tasks", task_tables(), units=no_io, fence=no_io, authority=namespace_context)
        artifacts = GuardedTaskArtifacts(None, units=no_io, fence=no_io)
        try:
            parts = build_parts(checked, spec=client.spec, deploy=client.deploy,
                models={}, secrets=object(), root=Path.cwd(), stores={"tasks": store}, task_artifacts=artifacts,
                memory=MEMORY_HOST)
        except Exception as error:
            print(repr(error.__context__), file=sys.stderr)
            print("memory import attempts: " + repr(attempted), file=sys.stderr)
            raise
        assert set(parts) == {"tasks"}
        assert "ws_write" in {binding.spec.name for binding in parts["tasks"].tools}
        loaded = sorted(name for name in sys.modules if name == "agentogami.capabilities.memory"
            or name.startswith("agentogami.capabilities.memory."))
        print(json.dumps({"attempted": attempted, "loaded": loaded, "parts": sorted(parts)}))
    ''').replace("MEMORY_HOST", "object()" if with_memory_host else "None")
    assert _run_fresh(code) == {"attempted": [], "loaded": [], "parts": ["tasks"]}


def _module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, body: str) -> str:
    """A module `name` in a folder first on `sys.path`, gone from `sys.modules` after the test."""
    (tmp_path / f"{name}.py").write_text(body, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, name, raising=False)
    return name


def _refusal(catalog: dict[str, str], capability_id: str) -> CapabilityRefused:
    with pytest.raises(CapabilityRefused) as refused:
        load_capability(catalog, capability_id)
    error = refused.value
    assert error.capability_id == capability_id
    assert capability_id in str(error), "a refusal names the capability"
    return error


def test_loader_refuses_an_id_the_catalog_does_not_know() -> None:
    error = _refusal(FAKE_CATALOG, "retrieval")
    assert "not in the catalog" in str(error)
    assert "fake-alpha, fake-beta" in str(error), "the known ids are listed"
    assert "none" in str(_refusal({}, "retrieval")), "an empty catalog says so"
    # Never a skip: one unknown id among enabled ones refuses the whole load, and nothing after it is imported.
    with pytest.raises(CapabilityRefused) as refused:
        load_capabilities(FAKE_CATALOG, ["retrieval", "fake-beta"])
    assert refused.value.capability_id == "retrieval"
    assert BETA not in sys.modules


def test_loader_refuses_a_module_that_does_not_import(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    missing = _refusal({"gone": "agentogami.testing.fakes.no_such_capability:descriptor"}, "gone")
    assert "does not import" in str(missing) and "ModuleNotFoundError" in str(missing)

    name = _module(tmp_path, monkeypatch, "capability_planted_0401", "raise RuntimeError('planted-secret-0401')\n")
    broken = _refusal({"boom": f"{name}:descriptor"}, "boom")
    assert "RuntimeError" in str(broken), "the error is named by its type"
    assert "planted-secret-0401" not in str(broken), "and never by its text, which may hold a value"


def test_loader_refuses_a_missing_attribute() -> None:
    error = _refusal({"fake-alpha": f"{ALPHA}:nope"}, "fake-alpha")
    assert "no attribute" in str(error) and "nope" in str(error)


def test_loader_refuses_an_object_that_is_not_a_descriptor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A class, a string, and an object with the right id that cannot build.
    name = _module(
        tmp_path, monkeypatch, "capability_half_0401",
        "class Half:\n    id = 'half'\n    version = '1'\n\ndescriptor = Half()\ntext = 'half'\n",
    )
    for capability_id, entry in (
        ("config", "agentogami.testing.fakes.capability:FakeConfig"),
        ("text", f"{name}:text"),
        ("half", f"{name}:descriptor"),
    ):
        assert "not a CapabilityDescriptor" in str(_refusal({capability_id: entry}, capability_id))


def test_loader_refuses_an_id_that_differs_from_its_key() -> None:
    error = _refusal({"renamed": f"{ALPHA}:descriptor"}, "renamed")
    assert "differs from its catalog key" in str(error)
    assert "fake-alpha" not in str(error), "unchecked descriptor IDs never enter diagnostics"
    assert "renamed" in str(error)


@pytest.mark.parametrize("entry", ["", "no-colon", ":descriptor", "module:", "a b:c", "agentogami.testing:two:colons"])
def test_loader_refuses_a_malformed_entry(entry: str) -> None:
    assert "module:Descriptor" in str(_refusal({"odd": entry}, "odd"))
