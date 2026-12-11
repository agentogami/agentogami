"""T04.01 (wiring): the host gives compose the catalog (work item 04.01; spec 04 README "Contracts", the Catalog
row: "`hosts.bootstrap` passes it to compose, because the kernel cannot import capabilities").

The catalog is stage 2's empty one, so a wiring that forgot it would behave the same today. These tests give
the host a catalog of fakes instead and watch it arrive:

- `test_open_kernel_gives_the_composer_the_catalog`: `open_kernel` builds its `Composer` with the host's catalog
  (the object, not a copy of the ids), and its own `validate` reads the same one: a spec that enables a catalog
  entry passes static validation (04.03), while an unlisted id refuses as unknown.
- `test_check_reads_the_catalog`: `agentogami check` tells the same two apart.
- `test_every_validate_and_composer_call_passes_the_catalog`: every call of `validate(` and `Composer(` in the
  host and in the conformance kit passes `catalog=CATALOG`, so the next caller added there cannot forget it
  (the calls the test lists at its end are the ones that exist).

`agentogami __main__` is covered by the AST test alone: its `main` needs a settings environment and a database.
"""

from __future__ import annotations

import ast
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

import agentogami.hosts.check as check
import agentogami.hosts.wiring as wiring
from agentogami.contracts import AgentSpec, SpecRejected
from agentogami.hosts.client import ClientFiles, load_client
from agentogami.testing.db import run_async

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "examples" / "assist_minimal"
FAKE_CATALOG = {"fake-alpha": "agentogami.testing.fakes.capability_alpha:descriptor"}


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A copy of the assist example with the capability `fake-alpha` enabled, its folder first on `sys.path`
    (compose imports its `tools` module by name), and `tools` out of `sys.modules` again at the end."""
    root = shutil.copytree(EXAMPLE, tmp_path / "client", ignore=shutil.ignore_patterns("__pycache__"))
    agent = root / "agent.yaml"
    agent.write_text(agent.read_text(encoding="utf-8") + "capabilities:\n  fake-alpha: {}\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(root))
    sys.modules.pop("tools", None)
    try:
        yield root
    finally:
        sys.modules.pop("tools", None)


def _without_capabilities(files: ClientFiles) -> ClientFiles:
    raw = yaml.safe_load((files.root / "agent.yaml").read_text(encoding="utf-8"))
    raw.pop("capabilities")
    return ClientFiles(root=files.root, env=files.env, spec=AgentSpec.model_validate(raw), deploy=files.deploy)


class _Stop(Exception):
    """Raised by the stand-in composer: `open_kernel` got as far as building it."""


def test_open_kernel_gives_the_composer_the_catalog(client: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wiring, "CATALOG", FAKE_CATALOG)
    seen: dict[str, Any] = {}

    class StandInComposer:
        def __init__(self, **kwargs: Any) -> None:
            seen.update(kwargs)
            raise _Stop

    monkeypatch.setattr(wiring, "Composer", StandInComposer)
    # This stand-in host has no database; the 0030 schema probe is proven in test_request_key_kernel_guard.py.
    async def _schema_current(_host: Any) -> None:
        return None
    monkeypatch.setattr(wiring, "_require_digest_request_keys", _schema_current)
    host = SimpleNamespace(settings=SimpleNamespace(client_id="c1"), secrets=object(), units=object(), artifacts=object())
    files = load_client(client, "dev")

    async def open_it(opened: ClientFiles) -> None:
        async with wiring.open_kernel(host, opened):  # type: ignore[arg-type]
            raise AssertionError("the stand-in composer stops the start")

    # An enabled, valid descriptor passes static validation without building it.
    with pytest.raises(_Stop):
        run_async(open_it(files))
    assert seen["catalog"] is FAKE_CATALOG and seen["client_root"] == files.root

    # And the composer is built with it (a spec that enables nothing gets past validate).
    with pytest.raises(_Stop):
        run_async(open_it(_without_capabilities(files)))
    assert seen["catalog"] is FAKE_CATALOG
    monkeypatch.setattr(wiring, "CATALOG", {})
    with pytest.raises(SpecRejected) as refused:
        run_async(open_it(files))
    [refusal] = refused.value.report["refusals"]
    assert (refusal["rule"], refusal["where"]) == ("capabilities", "capabilities.fake-alpha")
    assert "unknown capability" in refusal["message"]


def test_check_reads_the_catalog(client: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    known = check.check_client(client, "dev")
    assert known.validation is not None
    [refusal] = known.validation.refusals
    assert refusal.rule == "capabilities" and "unknown capability fake-alpha" in refusal.message
    assert "(known: code_sandbox, deep_search, delegation, email, exec, handoff, knowledge, memory, quality, retrieval, tasks, trg, ver, web, woocommerce)" in refusal.message

    monkeypatch.setattr(check, "CATALOG", FAKE_CATALOG)
    listed = check.check_client(client, "dev")
    assert listed.validation is not None
    assert listed.validation.ok and listed.validation.refusals == ()


CALLERS = (REPO / "agentogami" / "hosts", REPO / "agentogami" / "testing" / "conformance")
CATALOG_CALLS = frozenset({"validate", "Composer"})


# The one call of a name in CATALOG_CALLS that is not the compose import: `apply_ops(..., validate=None)` calls the
# callable its caller injected. In production that is `routes.composer.validate` (brain_designer_tools.designer_hooks),
# the host Composer's own method, bound to the catalog where wiring builds that Composer. Exactly (file, enclosing
# function, name); the name must also be that function's own parameter. Anything else is reported.
INJECTED = frozenset({("agentogami/hosts/brain_designer_ops.py", "apply_ops", "validate")})


def catalog_calls(tree: ast.AST, relpath: str = "", skipped: set[tuple[str, str, str]] | None = None) -> list[tuple[int, str, bool]]:
    """(line, name, passes the catalog) for each call of `validate(` or `Composer(` in *tree*; a call passes it
    with the keyword `catalog=CATALOG`, the name the host imports. A call in INJECTED is left out and added to
    *skipped*; its enclosing function is the nearest one, never an outer one."""
    calls: list[tuple[int, str, bool]] = []

    def visit(node: ast.AST, function: ast.AST | None) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            function = node
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in CATALOG_CALLS:
            name = node.func.id
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                arguments = function.args
                own = {a.arg for a in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs)}
                key = (relpath, function.name, name)
                if key in INJECTED and name in own:
                    if skipped is not None:
                        skipped.add(key)
                    function = None
                    node = None
            if node is not None:
                passed = any(
                    kw.arg == "catalog" and isinstance(kw.value, ast.Name) and kw.value.id == "CATALOG"
                    for kw in node.keywords
                )
                calls.append((node.lineno, name, passed))
        if node is not None:
            for child in ast.iter_child_nodes(node):
                visit(child, function)

    visit(tree, None)
    return sorted(calls)


def test_every_validate_and_composer_call_passes_the_catalog() -> None:
    seen: list[str] = []
    missing: list[str] = []
    skipped: set[tuple[str, str, str]] = set()
    for folder in CALLERS:
        for path in sorted(folder.rglob("*.py")):
            relpath = path.relative_to(REPO).as_posix()
            for line, name, passed in catalog_calls(ast.parse(path.read_text(encoding="utf-8"), filename=relpath), relpath, skipped):
                seen.append(f"{relpath}:{name}")
                if not passed:
                    missing.append(f"{relpath}:{line}: {name}(...)")
    assert missing == [], "pass catalog=CATALOG (from agentogami.capabilities.catalog)"
    assert skipped <= INJECTED, "only the allowlisted injected callables may be skipped"
    # The scan reads what exists today: the host's check, start checks, package and open_kernel, the kit's two.
    assert sorted(seen) == [
        "agentogami/hosts/admin_routing.py:validate",   # the operator's routing check: the spec as it is now
        "agentogami/hosts/admin_routing.py:validate",   # and the same spec with the proposed routes
        "agentogami/hosts/check.py:validate",   # check_agent: the design-time check, with 's retry floor
        "agentogami/hosts/check.py:validate",   # _check_agent: a served client's check with S2's door binding
        "agentogami/hosts/package.py:validate",
        "agentogami/hosts/start_checks.py:validate",  # the host's start, and the appliance's model screen (step 4)
        "agentogami/hosts/wiring.py:Composer",
        "agentogami/hosts/wiring.py:validate",
        "agentogami/testing/conformance/composition.py:Composer",
        "agentogami/testing/conformance/host_services.py:validate",  # 05.49: test_composition asks host_validation
    ]
    # And it bites.
    assert catalog_calls(ast.parse("validate(spec, deploy)\nComposer(client_id=1)\n")) == [
        (1, "validate", False), (2, "Composer", False),
    ]
    assert catalog_calls(ast.parse("validate(spec, deploy, catalog=other)\n")) == [(1, "validate", False)]
    assert catalog_calls(ast.parse("validate(spec, deploy, catalog=CATALOG)\n")) == [(1, "validate", True)]
    # The allowlisted injected callable is skipped (and reported as skipped) only as that exact (file, function, name) ...
    snippet = ast.parse("def apply_ops(spec, *, validate=None):\n    validate(spec)\n")
    found: set[tuple[str, str, str]] = set()
    assert catalog_calls(snippet, "agentogami/hosts/brain_designer_ops.py", found) == [] and found == INJECTED
    # ... the same snippet under another file or another function name is reported, even though the name is a parameter,
    assert catalog_calls(snippet, "agentogami/hosts/other.py") == [(2, "validate", False)]
    assert catalog_calls(ast.parse("def apply(spec, *, validate=None):\n    validate(spec)\n"),
                         "agentogami/hosts/brain_designer_ops.py") == [(2, "validate", False)]
    # ... a nested function does not inherit the exemption,
    nested = ast.parse("def apply_ops(spec, *, validate=None):\n    def inner():\n        validate(spec)\n")
    assert catalog_calls(nested, "agentogami/hosts/brain_designer_ops.py") == [(3, "validate", False)]
    # ... and so is a call of the allowlisted name that is not the function's own parameter.
    assert catalog_calls(ast.parse("def apply_ops(spec):\n    validate(spec)\n"),
                         "agentogami/hosts/brain_designer_ops.py") == [(2, "validate", False)]
