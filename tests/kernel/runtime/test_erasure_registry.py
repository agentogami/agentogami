"""Every place that can hold a workspace's data is registered with the step of the workspace erasure that removes it,
or with the reason it needs none. A table, a file family or a spool family that is not registered fails here, by name.

Pure unit tests: no database, no Docker. What is discovered, and from where:

- **Tables**: every table of the migrated schema, the kernel's `public` tables and every capability namespace (`cap_*`), read
  from `tests/kernel/state/golden/schema_snapshot.json`. That file IS the catalog after `alembic upgrade head` on an empty
  schema (`test_schema_snapshot_matches_golden` fails when it is not), so a revision that adds a table cannot reach `dev`
  without its name being here. The rule is "every table", not "every table with a workspace column": every kernel and
  capability table carries the tenancy columns (`test_the_golden_holds_every_table_the_metadata_declares`), and a table keyed
  by a run, an operation, a session or a source holds a workspace's data without naming the workspace (`messages`, `chunks`).
  A key-based guess would let exactly those through, so no table is presumed out of scope: each one says what removes it.
- **File families under the products root**: the workspace folder `<owner>/<workspace>/` is one family, emptied whole by the
  `physical` step (anything a feature writes inside it is covered by that). Everything else under the root lives in
  `<root>/.platform/<family>`, keyed by something other than the workspace folder. Those families are found by scanning the
  source of `agentogami/` and `clients/brain/src/` for the `.platform` path literal: `x / ".platform" / "<family>"`,
  `Path(".platform") / "<family>"` and `".platform/<family>"` name the family; a `.platform` directory handed whole to a
  store (`ResearchStore(root / ".platform")`) is registered by its module, with the families that store writes.
- **Go live spool families**: every request or answer id pattern the spool module defines (`golive_spool`: a module-level
  compiled pattern `^<prefix>-...`), plus the per-workspace state file, the deployer's agent folder and the download folder.

Each `Purged(step)` must name a step the coordinator really runs (a receipt name of `WorkspaceRetirement._steps`, or `physical`,
or `decision` for the decide transaction's hooks), so a registry entry cannot point at a step that does not exist.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from types import SimpleNamespace

from agentogami.contracts import Principal, PrincipalKind
from agentogami.hosts import erasure_registry as registry
from agentogami.kernel.events.registry import WorkspaceAttribution

REPO = Path(__file__).resolve().parents[3]
GOLDEN = REPO / "tests" / "kernel" / "state" / "golden" / "schema_snapshot.json"
SOURCES = (REPO / "agentogami", REPO / "clients" / "brain" / "src")
REGISTRY_FILE = "agentogami/hosts/erasure_registry.py"


def schema_tables() -> set[str]:
    """Every table of the migrated schema: `public` ones by name, namespaced ones as `<namespace>.<table>`."""
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    found = set(golden["tables"])
    for namespace, entry in golden["namespaces"].items():
        found |= {f"{namespace}.{name}" for name in entry["tables"]}
    return found


def _platform_family(node: ast.Constant, parents: dict) -> str:
    """The family a `.platform` literal names: the next path part when it is a literal, `*` when the directory is handed on."""
    if node.value.startswith(".platform/"):
        return node.value.split("/")[1] or "*"
    holder, parent = node, parents.get(node)
    if isinstance(parent, ast.Call) and node in parent.args:        # Path(".platform") / "<family>"
        holder, parent = parent, parents.get(parent)
        if isinstance(parent, ast.BinOp) and isinstance(parent.op, ast.Div) and parent.left is holder:
            return parent.right.value if isinstance(parent.right, ast.Constant) and isinstance(parent.right.value, str) else "*"
        return "*"
    if isinstance(parent, ast.BinOp) and isinstance(parent.op, ast.Div) and parent.right is holder:   # x / ".platform" / "<family>"
        outer = parents.get(parent)
        if (isinstance(outer, ast.BinOp) and isinstance(outer.op, ast.Div) and outer.left is parent
                and isinstance(outer.right, ast.Constant) and isinstance(outer.right.value, str)):
            return outer.right.value
    return "*"


def platform_families() -> set[tuple[str, str]]:
    """(module path, family) for every `.platform` path literal in the shipped source (docstrings excepted)."""
    found = set()
    for root in SOURCES:
        for path in sorted(root.rglob("*.py")):
            if "migrations" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                    continue
                if node.value != ".platform" and not node.value.startswith(".platform/"):
                    continue
                if isinstance(parents.get(node), ast.Expr):
                    continue  # a docstring names the folder; it writes nothing
                found.add((path.relative_to(REPO).as_posix(), _platform_family(node, parents)))
    return found


def spool_families() -> set[str]:
    """`spool:<prefix>-` for every request or answer id pattern `golive_spool` defines."""
    from agentogami.hosts import golive_spool
    found = set()
    for value in vars(golive_spool).values():
        if isinstance(value, re.Pattern):
            match = re.match(r"^\^([a-z]{2})-", value.pattern)
            if match:
                found.add(f"spool:{match.group(1)}-")
    return found


def coordinator_steps() -> set[str]:
    """The receipt names the coordinator really runs, read from its own `_steps` (built on inert collaborators: nothing runs)."""
    from agentogami.hosts.workspace_retirement import QualityFeedback, WorkspaceRetirement
    coordinator = WorkspaceRetirement(units=SimpleNamespace(_binding_units=object()), products=None, authority=None,
                                      extra=(QualityFeedback(),), code_sandbox=object())
    owner = Principal(client_id="c1", tenant_id="t1", subject_id="u1", kind=PrincipalKind.USER, scopes=frozenset())
    workspace = WorkspaceAttribution(workspace_id="ws_" + "a" * 12, client_id="c1", tenant_id="t1", subject_id="u1",
                                     kind="user")
    steps = coordinator._steps(owner, workspace, None)
    return {receipt for entries in steps.values() for receipt, _ in entries} | set(registry.STEPS_OUTSIDE_PURGE_ORDER)


def _what_to_add(kind: str, name: str) -> str:
    return (f"{kind} {name!r} can hold a workspace's data but {REGISTRY_FILE} does not say what removes it when the workspace "
            f"is erased. Add it to {registry.__name__}.{'TABLES' if kind == 'table' else 'FILES'}: either "
            f"`{name!r}: Purged(\"<step>\", \"<how>\")`, naming the step of WorkspaceRetirement._steps whose purge deletes it "
            f"(write the purge in the writer module of that table or file and call it from that step; the step keeps a receipt "
            f"and must be replay-safe), or `{name!r}: Kept(\"<why>\")` when it holds nothing of a workspace or must outlive it "
            f"(say which).  has the rule.")


def test_every_table_of_the_migrated_schema_is_registered_with_its_erasure():
    missing = sorted(schema_tables() - set(registry.TABLES))
    assert not missing, "\n".join(_what_to_add("table", name) for name in missing)


def test_the_registry_names_no_table_the_schema_does_not_have():
    stale = sorted(set(registry.TABLES) - schema_tables())
    assert not stale, f"{REGISTRY_FILE} TABLES names tables the migrated schema does not have (renamed or dropped?): {stale}"


def test_every_platform_file_family_is_registered_with_its_erasure():
    found = platform_families()
    named = {f".platform/{family}" for _, family in found if family != "*"}
    missing = sorted(named - set(registry.FILES))
    assert not missing, "\n".join(_what_to_add("file family", name) for name in missing)
    handed = sorted({module for module, family in found if family == "*"} - set(registry.PLATFORM_DIR_USERS))
    assert not handed, (f"these modules hand the `.platform` folder itself to a store, so the scan cannot see which files they "
                        f"write there: {handed}. Add each to {registry.__name__}.PLATFORM_DIR_USERS with the families it writes "
                        f"(`'<module>': ('.platform/<family>', ...)`), and each family to FILES.")
    for module, families in registry.PLATFORM_DIR_USERS.items():
        for family in families:
            assert family in registry.FILES, _what_to_add("file family", family) + f" (written through {module})"


def test_the_registry_names_no_platform_family_the_source_does_not_write():
    found = platform_families()
    written = ({f".platform/{family}" for _, family in found if family != "*"}
               | {family for families in registry.PLATFORM_DIR_USERS.values() for family in families})
    stale = sorted(name for name in registry.FILES if name.startswith(".platform/") and name not in written)
    assert not stale, f"{REGISTRY_FILE} FILES names `.platform` families no source writes any more: {stale}"
    gone = sorted(set(registry.PLATFORM_DIR_USERS) - {module for module, family in found if family == "*"})
    assert not gone, f"{REGISTRY_FILE} PLATFORM_DIR_USERS names modules that no longer hand `.platform` on: {gone}"


def test_every_go_live_spool_family_is_registered_with_its_erasure():
    missing = sorted(spool_families() - set(registry.FILES))
    assert not missing, "\n".join(_what_to_add("spool family", name) for name in missing)
    for fixed in ("workspace folder", "spool:state/<workspace>.json", "golive:<home>/<workspace>/", "golive:volumes",
                  "downloads:<downloads>/<workspace>/"):
        assert fixed in registry.FILES, f"{REGISTRY_FILE} FILES lost its entry for {fixed!r}"


def test_every_registered_purge_names_a_step_the_coordinator_runs():
    steps = coordinator_steps()
    wrong = sorted((name, entry.step) for name, entry in {**registry.TABLES, **registry.FILES}.items()
                   if isinstance(entry, registry.Purged) and entry.step not in steps)
    assert not wrong, (f"these registry entries name a step WorkspaceRetirement does not run: {wrong}. The steps are "
                       f"{sorted(steps)}; add the step to WorkspaceRetirement._steps (and PURGE_ORDER) or name the right one.")
    for name, entry in {**registry.TABLES, **registry.FILES}.items():
        assert isinstance(entry, (registry.Purged, registry.Kept)), name
        assert (entry.how if isinstance(entry, registry.Purged) else entry.why).strip(), f"{name}: say how or why"


def test_a_new_table_or_family_fails_with_what_to_add(monkeypatch):
    """The failure a future builder meets: the name, and the two ways to register it."""
    monkeypatch.delitem(registry.TABLES, "cap_memory.files")
    try:
        test_every_table_of_the_migrated_schema_is_registered_with_its_erasure()
    except AssertionError as failure:
        text = str(failure)
    else:
        raise AssertionError("an unregistered table passed")
    assert "'cap_memory.files'" in text and "Purged(" in text and "Kept(" in text and "WorkspaceRetirement._steps" in text
    monkeypatch.setitem(registry.TABLES, "cap_memory.files", registry.Purged("no-such-step", "x"))
    try:
        test_every_registered_purge_names_a_step_the_coordinator_runs()
    except AssertionError as failure:
        assert "no-such-step" in str(failure)
    else:
        raise AssertionError("a purge naming a step that does not exist passed")


def test_the_platform_scan_finds_a_new_family_the_way_a_feature_writes_it(tmp_path):
    """The scan sees the three spellings a feature uses (an unmerged branch writes `Path(".platform") / "email-relay"`)."""
    source = ('from pathlib import Path\n'
              'LEDGER = Path(".platform") / "email-relay"\n'
              'def f(root):\n'
              '    a = root / ".platform" / "live-notices" / "x"\n'
              '    b = root / ".platform"\n'
              '    return ".platform/cache/x", a, b\n')
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    families = sorted(_platform_family(node, parents) for node in ast.walk(tree)
                      if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith(".platform"))
    assert families == ["*", "cache", "email-relay", "live-notices"]


def test_the_email_files_of_a_workspace_are_registered_with_the_live_mail_step():
    """Batch 4 seam: the platform's email relay ledger and the staff-notice files hold a workspace's data; `live_mail` removes them."""
    from agentogami.hosts.erasure_registry import FILES, Purged
    for family in (".platform/email-relay", ".platform/live-notices"):
        assert isinstance(FILES[family], Purged) and FILES[family].step == "live_mail", family
