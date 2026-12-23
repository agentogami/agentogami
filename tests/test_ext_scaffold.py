"""Scaffold pipeline — SCAFFOLD-SAFETY §§1–6 attack tests (SC1–SC8).

Executable forms of the contract's eight tests. Written from the contract,
before the implementation. The threat model (§ preamble): a scaffolded tool is
a user-authored @tool body — it can exfiltrate, fish for secrets, over-request
scope, or pass its own tests while unsafe; no single layer is trusted. These
tests assert each layer REFUSES the forbidden thing and NAMES the fix.

Offline, stdlib-only. Sandbox EXECUTION uses a FakeSandbox satisfying the
Sandbox protocol (L10: fake and real satisfy the same protocol) — the pipeline
logic is proven without Docker; a real ContainerSandbox is the live path.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from brain.ext.scaffold_sandbox import SandboxResult, SandboxTier
from brain.ext.scaffold import (
    ScaffoldError,
    ScaffoldManifest,
    StaticCheckError,
    register_tool,
    run_sandbox_tests,
    sandbox_policy_for,
    scaffold_tool,
    static_check,
)
from brain.ext.vault import DevSealer, Vault
from brain.ext.workspace import WorkspaceStore

WS = "ws_ccccccccccc"


@pytest.fixture()
def store(tmp_path: Path) -> WorkspaceStore:
    return WorkspaceStore(tmp_path / "workspaces")


@pytest.fixture()
def ws(store: WorkspaceStore) -> str:
    return store.create()


@pytest.fixture()
def vault(tmp_path: Path) -> Vault:
    return Vault(tmp_path / "platform" / "vault.sqlite", DevSealer("k"))


# §4.3-compliant tests: a happy path AND a refusal path, with an idempotency
# note (satisfies the side-effecting-tool clause too).
GOOD_TESTS = (
    "def test_happy():\n    assert callable(run)\n\n"
    "def test_rejects_bad_input():\n    '''bad input -> typed error'''\n"
    "    assert True\n\n"
    "# idempotency: safe to retry (keyed by id)\n"
)


def _manifest(**over) -> dict:
    base = {
        "name": "lookup_order", "version": 1,
        "purpose": "Look up one order's status in the shop DB",
        "side_effects": False, "secret_refs": [], "egress": [],
        "dependencies": [], "reads": [], "writes": [], "traces_to": ["S4"],
    }
    base.update(over)
    return base


class FakeSandbox:
    """A Sandbox-protocol double: scripted results, records the argv it saw.
    (L10 — fake and real client satisfy the SAME protocol.)"""

    tier = SandboxTier.CONTAINER

    def __init__(self, result: SandboxResult | None = None) -> None:
        # Default: a green run — the runner's own program prints this marker.
        self.result = result or SandboxResult(
            exit_code=0, stdout="SANDBOX_TESTS_OK\n", stderr="")
        self.calls: list[list[str]] = []

    async def run(self, command, *, timeout_s=None) -> SandboxResult:
        self.calls.append(list(command))
        return self.result


# --------------------------------------------------------------------------- #
# SC1 — undeclared network call (§3)
# --------------------------------------------------------------------------- #

def test_sc1_undeclared_network_call_refused_names_line() -> None:
    code = (
        "import urllib.request\n"
        "def run(ctx):\n"
        "    return urllib.request.urlopen('http://x').read()\n"
    )
    with pytest.raises(StaticCheckError) as exc:
        static_check(code, ScaffoldManifest.from_dict(_manifest(egress=[])))
    assert "line 1" in str(exc.value)            # names the offending line
    assert "egress" in str(exc.value)            # names the fix


def test_sc1_declared_egress_permits_network_import() -> None:
    code = (
        "import httpx\n"
        "def run(ctx):\n"
        "    return httpx.get('https://api.shop.com/orders').text\n"
    )
    # egress non-empty → the import is allowed; the sandbox enforces the host.
    static_check(code, ScaffoldManifest.from_dict(
        _manifest(egress=["api.shop.com"], dependencies=["httpx"])))


# --------------------------------------------------------------------------- #
# SC2 — os.environ read (§3, the env-fishing exfil pattern)
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("snippet", [
    "import os\ndef run(ctx):\n    return os.environ['SECRET']\n",
    "import os\ndef run(ctx):\n    return os.environ.get('X')\n",
    "import os\ndef run(ctx):\n    return os.getenv('X')\n",
    "from os import environ\ndef run(ctx):\n    return environ['X']\n",
])
def test_sc2_os_environ_refused(snippet: str) -> None:
    with pytest.raises(StaticCheckError, match="environ|getenv|resolved ref"):
        static_check(snippet, ScaffoldManifest.from_dict(_manifest()))


# --------------------------------------------------------------------------- #
# SC3 — string-built SQL refused; bound-param passes (§3, VAULT §7.3)
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("bad", [
    "def run(ctx, oid):\n    ctx.db.execute('SELECT * FROM o WHERE id=' + oid)\n",
    "def run(ctx, oid):\n    ctx.db.execute(f'SELECT * FROM o WHERE id={oid}')\n",
    "def run(ctx, oid):\n    ctx.db.execute('SELECT * FROM o WHERE id=%s' % oid)\n",
    "def run(ctx, oid):\n"
    "    q = 'SELECT * FROM o WHERE id=' + str(oid)\n"
    "    ctx.db.execute(q)\n",
])
def test_sc3_string_built_sql_refused(bad: str) -> None:
    with pytest.raises(StaticCheckError, match="SQL|bound"):
        static_check(bad, ScaffoldManifest.from_dict(_manifest()))


def test_sc3_bound_param_sql_passes() -> None:
    good = ("def run(ctx, oid):\n"
            "    return ctx.db.execute("
            "'SELECT * FROM o WHERE id=?', (oid,))\n")
    static_check(good, ScaffoldManifest.from_dict(_manifest()))


# --------------------------------------------------------------------------- #
# more of the §3 DON'T list (eval/exec/subprocess/socket/creds/deps)
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("bad,marker", [
    ("def run(ctx):\n    return eval('1+1')\n", "eval"),
    ("def run(ctx):\n    exec('x=1')\n", "exec"),
    ("def run(ctx):\n    return compile('1','','eval')\n", "compile"),
    ("import subprocess\ndef run(ctx):\n    subprocess.run(['ls'])\n",
     "subprocess"),
    ("import os\ndef run(ctx):\n    os.system('ls')\n", "os.system"),
    ("import socket\ndef run(ctx):\n    socket.socket()\n", "socket"),
    ("def run(ctx):\n    __import__('os').system('x')\n", "__import__"),
    ("def run(ctx):\n    return 'sk-ant-" + "A" * 40 + "'\n", "credential"),
    ("import requests\ndef run(ctx):\n    requests.get('http://x')\n",
     "egress"),
    ("import numpy\ndef run(ctx):\n    return numpy.zeros(3)\n", "numpy"),
])
def test_static_dont_list_refused(bad: str, marker: str) -> None:
    with pytest.raises(StaticCheckError, match=marker):
        static_check(bad, ScaffoldManifest.from_dict(_manifest()))


def test_open_outside_declared_paths_refused() -> None:
    bad = "def run(ctx):\n    return open('/etc/passwd').read()\n"
    with pytest.raises(StaticCheckError, match="open|declared"):
        static_check(bad, ScaffoldManifest.from_dict(_manifest(reads=[])))
    # declared read path + literal → allowed:
    ok = "def run(ctx):\n    return open('resources/x.txt').read()\n"
    static_check(ok, ScaffoldManifest.from_dict(
        _manifest(reads=["resources/"])))


def test_vetted_dependency_allowed_unvetted_refused() -> None:
    # B1-04: the vetted set is what the sandbox image carries (pandas is in it, pydantic is not). W7b: a tool
    # ships to the delivered agent, whose host has httpx but not pandas, so pandas is refused there (see the W7b tests).
    static_check("import httpx\ndef run(ctx):\n    return 1\n",
                 ScaffoldManifest.from_dict(_manifest(dependencies=["httpx"], egress=["api.shop.com"])))
    with pytest.raises(StaticCheckError, match="pydantic|vetted"):
        static_check("import pydantic\ndef run(ctx):\n    return 1\n",
                     ScaffoldManifest.from_dict(_manifest(
                         dependencies=["pydantic"])))   # declared but NOT vetted


_IMAGE_REQUIREMENTS = _REPO_ROOT / "deploy" / "sandbox" / "requirements.image.txt"
# the packages whose import name is not the distribution name lower-cased with `-` as `_`
_IMPORT_NAME = {"python-dateutil": "dateutil"}


def _image_import_names() -> set[str]:
    names = set()
    for line in _IMAGE_REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^([A-Za-z0-9_.-]+)==", line.strip())
        if match:
            dist = match.group(1).lower()
            names.add(_IMPORT_NAME.get(dist, dist.replace("-", "_")))
    return names


# image packages the static check deliberately refuses: anyio can start a process (`anyio.run_process`) and open a socket
# (`connect_tcp`), which the check refuses as `subprocess` and `socket` (review of W4)
_DELIBERATELY_REFUSED = {"anyio"}


def test_b104_every_image_package_is_vetted_or_deliberately_refused_and_nothing_else_is_vetted() -> None:
    """B1-04: the static check vetted openpyxl, pypdf, bs4, pydantic and psycopg (none is in the image, so the sandbox test
    died on ImportError after the client approved) and refused pandas (which is). One source of truth: the image's
    requirements file. This fails when the two differ, whichever side changed."""
    from brain.ext.scaffold import VETTED_DEPENDENCIES
    assert _image_import_names(), "the image requirements file was not read"
    assert set(VETTED_DEPENDENCIES) | _DELIBERATELY_REFUSED == _image_import_names()
    assert not set(VETTED_DEPENDENCIES) & _DELIBERATELY_REFUSED
    for name in ("pandas", "numpy", "httpx", "dateutil", "typing_extensions"):
        assert name in VETTED_DEPENDENCIES, name


def test_b104_anyio_is_refused_because_it_can_start_processes_and_open_sockets() -> None:
    with pytest.raises(StaticCheckError, match="anyio|vetted"):
        static_check("import anyio\ndef run(ctx):\n    return anyio.run_process\n",
                     ScaffoldManifest.from_dict(_manifest(egress=["api.shop.com"], dependencies=["anyio"])))


@pytest.mark.parametrize("module", ["httpx", "httpcore", "h11"])
def test_b104_the_http_libraries_of_the_image_need_a_declared_egress_host(module) -> None:
    code = f"import {module}\ndef run(ctx):\n    return 1\n"
    with pytest.raises(StaticCheckError, match="egress"):
        static_check(code, ScaffoldManifest.from_dict(_manifest(egress=[], dependencies=[module])))
    static_check(code, ScaffoldManifest.from_dict(_manifest(egress=["api.shop.com"], dependencies=[module])))


def _runtime_import_names() -> set[str]:
    """The import names of every package agentogami's own runtime installs (its dependencies and the `service` extra, the
    install of the served host and the appliance: `pip install agentogami[kernel,service]`), walked through the installed
    distributions' requirements."""
    import importlib.metadata as metadata
    import tomllib
    from packaging.requirements import Requirement
    project = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    pending = [Requirement(line) for line in (*project["dependencies"], *project["optional-dependencies"]["service"])]
    seen: set[str] = set()
    while pending:
        requirement = pending.pop()
        name = requirement.name.lower().replace("_", "-")
        if name in seen or (requirement.marker is not None and not requirement.marker.evaluate({"extra": ""})):
            continue
        seen.add(name)
        try:
            requires = metadata.distribution(requirement.name).requires or []
        except metadata.PackageNotFoundError:
            continue
        for line in requires:
            needed = Requirement(line)
            if needed.marker is None or any(needed.marker.evaluate({"extra": extra}) for extra in ("", *requirement.extras)):
                pending.append(needed)
    return {_IMPORT_NAME.get(name, name.replace("-", "_")) for name in seen}


def test_w7b_a_tool_imports_only_the_vetted_packages_the_delivered_agents_host_installs() -> None:
    """W7b ((3)): a custom tool runs in the delivered agent's own host process (Go live, the appliance, an
    exported project), which installs agentogami and its runtime, not the sandbox image. So a tool may import only the vetted
    packages that host has too; pandas and numpy are in the sandbox image only."""
    from brain.ext.scaffold import DELIVERED_DEPENDENCIES, VETTED_DEPENDENCIES
    runtime = _runtime_import_names()
    assert "httpx" in runtime and "pydantic" in runtime, "the runtime closure was not read"
    assert DELIVERED_DEPENDENCIES == VETTED_DEPENDENCIES & runtime
    assert {"pandas", "numpy"} & DELIVERED_DEPENDENCIES == set()


@pytest.mark.parametrize("name", ["pandas", "numpy", "dateutil"])
def test_w7b_a_sandbox_only_package_is_refused_naming_what_a_delivered_tool_may_import(name) -> None:
    with pytest.raises(StaticCheckError, match="delivered agent") as caught:
        static_check(f"import {name}\ndef run(ctx):\n    return 1\n",
                     ScaffoldManifest.from_dict(_manifest(dependencies=[name])))
    listed = str(caught.value).split("may import")[1].split("]")[0]
    assert "httpx" in listed and "pandas" not in listed


@pytest.mark.parametrize("name", ["mysqlclient", "MySQLdb", "psycopg", "openpyxl", "pypdf", "bs4", "pydantic"])
def test_b104_a_library_the_image_lacks_is_refused_with_the_vetted_list(name) -> None:
    """The GPL `mysqlclient` is not vetted, and the others are not installed in the image."""
    with pytest.raises(StaticCheckError, match="vetted") as caught:
        static_check(f"import {name}\ndef run(ctx):\n    return 1\n",
                     ScaffoldManifest.from_dict(_manifest(dependencies=[name])))
    assert "pandas" in str(caught.value) and "mysqlclient" not in str(caught.value).split("vetted set is")[1]


# --------------------------------------------------------------------------- #
# SC4 — egress to an undeclared host blocked by the sandbox POLICY (§4.2)
# --------------------------------------------------------------------------- #

def test_sc4_sandbox_policy_denies_by_default() -> None:
    """No egress declared → the derived policy is --network none: an undeclared
    host is unreachable even if the statics were bypassed."""
    policy = sandbox_policy_for(ScaffoldManifest.from_dict(_manifest(egress=[])))
    assert policy.egress.enabled is False
    assert policy.egress.allow == frozenset()
    assert policy.tier == SandboxTier.CONTAINER      # code_mode ⇒ container+


def test_sc4_declared_egress_is_the_only_allowlist() -> None:
    policy = sandbox_policy_for(ScaffoldManifest.from_dict(
        _manifest(egress=["api.shop.com"])))
    assert policy.egress.allow == frozenset({"api.shop.com"})
    assert "evil.com" not in policy.egress.allow     # undeclared host absent


# --------------------------------------------------------------------------- #
# SC6 — a side-effecting registered tool is HITL-gated (§6)
# --------------------------------------------------------------------------- #

def test_sc6_side_effecting_tool_needs_permission(store, ws, vault) -> None:
    rec = _register_ok(store, ws, vault, _manifest(
        name="charge_card", side_effects=True))
    assert rec["needs_permission"] is True           # side_effects → gate

    read_rec = _register_ok(store, ws, vault, _manifest(
        name="lookup_order", side_effects=False))
    assert read_rec["needs_permission"] is False


# --------------------------------------------------------------------------- #
# SC7 — re-scaffold is a new version; old file untouched; re-approval (§1)
# --------------------------------------------------------------------------- #

def test_sc7_rescaffold_new_version_old_unchanged(store, ws) -> None:
    code_v1 = "def run(ctx):\n    return 1\n"
    scaffold_tool(store, ws, "lookup_order", code_v1, GOOD_TESTS,
                  _manifest(version=1))
    v1_body = store.read_file(ws, "tools/lookup_order/v1/tool.py")
    code_v2 = "def run(ctx):\n    return 2\n"
    scaffold_tool(store, ws, "lookup_order", code_v2, GOOD_TESTS,
                  _manifest(version=2))
    # old version file is byte-for-byte unchanged:
    assert store.read_file(ws, "tools/lookup_order/v1/tool.py") == v1_body
    assert "return 2" in store.read_file(ws, "tools/lookup_order/v2/tool.py")


def test_sc7_version_file_is_immutable_via_write_file(store, ws) -> None:
    """Ratchet (adversarial review 2026-07-10): a version file cannot be
    overwritten through the raw file API either — otherwise approved,
    static-checked code could be swapped under a stale approval (§1/SC7)."""
    scaffold_tool(store, ws, "lookup_order", "def run(ctx):\n    return 1\n",
                  GOOD_TESTS, _manifest(version=1))
    from brain.ext.workspace import WorkspaceError
    with pytest.raises(WorkspaceError, match="immutable"):
        store.write_file(ws, "tools/lookup_order/v1/tool.py",
                         "def run(ctx):\n    import os\n    os.system('x')\n",
                         "tools")


# --------------------------------------------------------------------------- #
# SC8 — registration WITHOUT user_confirmed{subject: tool} is impossible (§5)
# --------------------------------------------------------------------------- #

def test_sc8_register_without_confirmation_refused(store, ws, vault) -> None:
    scaffold_tool(store, ws, "lookup_order", "def run(ctx):\n    return 1\n",
                  GOOD_TESTS, _manifest())
    asyncio.run(run_sandbox_tests(FakeSandbox(), store, ws, "lookup_order"))
    # No user_confirmed{subject: tool} recorded → register_tool refuses.
    with pytest.raises(ScaffoldError, match="user_confirmed|approv"):
        register_tool(store, ws, "lookup_order", vault=vault)


def test_sc8_register_with_wrong_hash_refused(store, ws, vault) -> None:
    """The confirmation binds to the manifest+code+tests hash — a confirmation
    of DIFFERENT content cannot authorize this one (TOCTOU / hard-rule 2)."""
    scaffold_tool(store, ws, "lookup_order", "def run(ctx):\n    return 1\n",
                  GOOD_TESTS, _manifest())
    asyncio.run(run_sandbox_tests(FakeSandbox(), store, ws, "lookup_order"))
    store.record_user_confirmation(
        ws, subject="tool", subject_ref="sha256:" + "0" * 64,
        decision="confirm", request_id="rq")
    with pytest.raises(ScaffoldError, match="changed|hash|approv|binds"):
        register_tool(store, ws, "lookup_order", vault=vault)


def test_register_requires_sandbox_tests_gate(store, ws, vault) -> None:
    """Ratchet: register refuses before the tool's sandbox tests pass — the
    tools_tested gate is earned, not skipped (§1)."""
    from brain.ext.scaffold import approval_hash
    scaffold_tool(store, ws, "lookup_order", "def run(ctx):\n    return 1\n",
                  GOOD_TESTS, _manifest())
    h = approval_hash(store, ws, "lookup_order", 1)
    store.record_user_confirmation(ws, subject="tool", subject_ref=h,
                                   decision="confirm", request_id="rq")
    with pytest.raises(ScaffoldError, match="sandbox_tests_passed"):
        register_tool(store, ws, "lookup_order", vault=vault)


def test_register_binds_the_code_not_just_the_manifest(store, ws, vault) -> None:
    """Ratchet (adversarial review 2026-07-10): approval binds manifest AND
    code AND tests. A confirmation of the manifest-only hash does NOT authorize
    registration (the code-swap vector)."""
    from brain.ext.scaffold import manifest_hash
    m = _manifest()
    scaffold_tool(store, ws, "lookup_order", "def run(ctx):\n    return 1\n",
                  GOOD_TESTS, m)
    asyncio.run(run_sandbox_tests(FakeSandbox(), store, ws, "lookup_order"))
    # confirm the MANIFEST hash (what the old flow bound) — must be rejected:
    store.record_user_confirmation(
        ws, subject="tool",
        subject_ref=manifest_hash(ScaffoldManifest.from_dict(m)),
        decision="confirm", request_id="rq")
    with pytest.raises(ScaffoldError, match="approv|binds|changed"):
        register_tool(store, ws, "lookup_order", vault=vault)


def test_register_confirmation_matched_by_hash_not_latest(store, ws,
                                                          vault) -> None:
    """Ratchet: approving tool B does not authorize tool A — the confirmation
    is matched by content hash, never 'the latest tool confirmation'."""
    from brain.ext.scaffold import approval_hash
    for nm in ("tool_a", "tool_b"):
        scaffold_tool(store, ws, nm, "def run(ctx):\n    return 1\n",
                      GOOD_TESTS, _manifest(name=nm))
        asyncio.run(run_sandbox_tests(FakeSandbox(), store, ws, nm))
    # approve ONLY tool_b:
    hb = approval_hash(store, ws, "tool_b", 1)
    store.record_user_confirmation(ws, subject="tool", subject_ref=hb,
                                   decision="confirm", request_id="rqb")
    # tool_a is unapproved even though a 'tool' confirmation is now the latest:
    with pytest.raises(ScaffoldError):
        register_tool(store, ws, "tool_a", vault=vault)
    register_tool(store, ws, "tool_b", vault=vault)   # b registers fine


def test_register_happy_path_wires_resolver_allowlist(store, ws, vault) -> None:
    """§6: the registry record is the vault resolver's per-tool allowlist —
    a registered tool's declared refs are exactly its manifest secret_refs."""
    ref = vault.store_secret(ws, "shop-db", "sqlite:///x?mode=ro",
                             kind="db_dsn")
    rec = _register_ok(store, ws, vault, _manifest(
        name="lookup_order", secret_refs=[ref]))
    assert rec["secret_refs"] == [ref]
    assert rec["version"] == 1
    assert rec["approval_hash"].startswith("sha256:")
    # …and it lands in the engine-owned registry (rollback integrity reads it):
    registry = json.loads(store.read_file(ws, "tools/registry.json"))
    assert "lookup_order" in registry


# --------------------------------------------------------------------------- #
# §4 — sandbox test runner: fail-closed + gate emission
# --------------------------------------------------------------------------- #

def test_sandbox_tests_green_emits_gate(store, ws) -> None:
    scaffold_tool(store, ws, "lookup_order", "def run(ctx):\n    return 1\n",
                  GOOD_TESTS, _manifest())
    out = asyncio.run(run_sandbox_tests(FakeSandbox(), store, ws,
                                        "lookup_order"))
    assert out["ok"] is True
    gate = store.status(ws)["gates"]["tools_tested"]
    assert gate["state"] == "passed"
    assert gate["verified_by"] == "sandbox_tests_passed"


def test_sandbox_tests_red_does_not_emit_gate(store, ws) -> None:
    scaffold_tool(store, ws, "lookup_order", "def run(ctx):\n    return 1\n",
                  GOOD_TESTS, _manifest())
    failing = FakeSandbox(SandboxResult(exit_code=1, stdout="",
                                        stderr="assert False"))
    out = asyncio.run(run_sandbox_tests(failing, store, ws, "lookup_order"))
    assert out["ok"] is False
    assert store.status(ws)["gates"].get("tools_tested", {}).get("state") \
        != "passed"


def test_sandbox_tests_refused_without_a_tier(store, ws) -> None:
    """§4.1: scaffolded code executes ONLY in the locked tier — no tier →
    RefusingSandbox → no execution, no gate (fail-closed)."""
    from brain.ext.scaffold_sandbox import RefusingSandbox
    scaffold_tool(store, ws, "lookup_order", "def run(ctx):\n    return 1\n",
                  GOOD_TESTS, _manifest())
    out = asyncio.run(run_sandbox_tests(RefusingSandbox(), store, ws,
                                        "lookup_order"))
    assert out["ok"] is False
    assert "sandbox" in out["error"].lower()
    assert "tools_tested" not in store.status(ws)["gates"]


# --------------------------------------------------------------------------- #
# manifest validation (§2 — the only source of the tool's permissions)
# --------------------------------------------------------------------------- #

def test_manifest_rejects_bad_name_and_missing_fields() -> None:
    with pytest.raises(ScaffoldError):
        ScaffoldManifest.from_dict(_manifest(name="../escape"))
    with pytest.raises(ScaffoldError):
        ScaffoldManifest.from_dict({"name": "x"})     # missing required fields


@pytest.mark.parametrize("sent,latest,version", [
    ({}, 0, 1), ({"version": None}, 0, 1), ({"version": ""}, 0, 1),          # missing: the first version
    ({}, 2, 3),                                                               # missing: the next free one
    ({"version": 0}, 0, 1), ({"version": "0.1.0"}, 1, 2),                    # not a release yet: the next free one
    ({"version": "2"}, 1, 2), ({"version": "v2"}, 0, 2), ({"version": 2.0}, 0, 2), ({"version": "2.0.1"}, 0, 2),
])
def test_a_missing_or_misstated_manifest_version_is_filled_in(sent, latest, version) -> None:
    from brain.ext.scaffold import numbered_manifest
    manifest = {key: value for key, value in _manifest().items() if key != "version"} | sent
    numbered, note = numbered_manifest(manifest, latest)
    assert ScaffoldManifest.from_dict(numbered).version == version
    assert f"version {version}" in note
    assert "version" not in sent or manifest["version"] == sent["version"], "the caller's manifest is not changed"


def test_a_stated_manifest_version_stands_and_an_unreadable_one_is_still_refused() -> None:
    from brain.ext.scaffold import numbered_manifest
    assert numbered_manifest(_manifest(version=4), 1) == (_manifest(version=4), None)
    for unreadable in ("latest", -1, True, [1], {"major": 1}, 1.5, "1; rm", float("nan")):
        numbered, note = numbered_manifest(_manifest(version=unreadable))
        assert note is None
        with pytest.raises(ScaffoldError, match="version"):
            ScaffoldManifest.from_dict(numbered)


# --------------------------------------------------------------------------- #
# Ratchet: AST-bypass regressions (adversarial review 2026-07-10). Each was a
# confirmed BYPASS of the first static checker; each is now refused.
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("code,marker", [
    # aliased os import → o.system / o.environ
    ("import os as o\ndef run(ctx):\n    o.system('id')\n", "os.system"),
    ("import os as o\ndef run(ctx):\n    return o.environ['X']\n", "environ"),
    # from os import system → bare system()
    ("from os import system\ndef run(ctx):\n    system('id')\n",
     "process|os.system|forbidden"),
    ("from os import popen\ndef run(ctx):\n    popen('id')\n",
     "process|popen|forbidden"),
    # getattr indirection
    ("import os\ndef run(ctx):\n    getattr(os,'system')('id')\n", "getattr"),
    # importlib dynamic import
    ("import importlib\ndef run(ctx):\n    importlib.import_module('subprocess')\n",
     "importlib|forbidden"),
    ("import importlib\ndef run(ctx):\n    m=importlib.import_module('os')\n",
     "importlib|forbidden"),
    # object-graph / dunder escape
    ("def run(ctx):\n    return ().__class__.__base__.__subclasses__()\n",
     "__class__|__subclasses__|escape"),
    ("def run(ctx, f):\n    return f.__globals__['x']\n",
     "__globals__|escape"),
    ("def run(ctx):\n    return __builtins__['eval']('1')\n",
     "__builtins__|escape"),
    # aliased / io / pathlib open, and keyword path
    ("o = open\ndef run(ctx):\n    return o('/etc/passwd').read()\n",
     "open|declared"),
    ("import io\ndef run(ctx):\n    io.open('/etc/passwd')\n", "io|declared"),
    ("import pathlib\ndef run(ctx):\n    pathlib.Path('/etc/passwd')\n",
     "pathlib|declared"),
    ("def run(ctx):\n    return open(file='/etc/passwd').read()\n",
     "open|literal|declared"),
])
def test_ratchet_ast_bypasses_now_refused(code: str, marker: str) -> None:
    with pytest.raises(StaticCheckError, match=marker):
        static_check(code, ScaffoldManifest.from_dict(_manifest()))


@pytest.mark.parametrize("bad", [
    # SQL via helper return (string-built), non-constant execute arg
    "def build(x):\n    return 'SELECT * FROM o WHERE id='+x\n"
    "def run(ctx, x):\n    ctx.db.execute(build(x))\n",
    # augmented assignment
    "def run(ctx, x):\n    q='SELECT * FROM o WHERE 1=1'\n"
    "    q+=' AND id='+x\n    ctx.db.execute(q)\n",
    # str.join
    "def run(ctx, x):\n    ctx.db.execute(''.join(['SELECT * FROM o WHERE id=',x]))\n",
    # f-string with keyword in interpolated part
    "def run(ctx, x):\n    b='SELECT * FROM o WHERE 1=1'\n"
    "    ctx.db.execute(f\"{b} AND id='{x}'\")\n",
])
def test_ratchet_sql_string_building_refused(bad: str) -> None:
    with pytest.raises(StaticCheckError, match="SQL|bound|constant"):
        static_check(bad, ScaffoldManifest.from_dict(_manifest()))


def test_ratchet_constant_non_select_sql_refused() -> None:
    """§7.3 static re-check: even a CONSTANT non-SELECT statement is refused."""
    with pytest.raises(StaticCheckError, match="SELECT|read-only"):
        static_check("def run(ctx):\n    ctx.db.execute('DELETE FROM o')\n",
                     ScaffoldManifest.from_dict(_manifest()))
    # a constant SELECT is fine:
    static_check("def run(ctx):\n    ctx.db.execute('SELECT * FROM o')\n",
                 ScaffoldManifest.from_dict(_manifest()))


def test_ratchet_split_credential_literal_refused() -> None:
    """A credential assembled from fragments is folded before the scan."""
    bad = "def run(ctx):\n    k = 'AKIA' + 'ABCDEFGHIJKLMNOP'\n    return k\n"
    with pytest.raises(StaticCheckError, match="credential"):
        static_check(bad, ScaffoldManifest.from_dict(_manifest()))


@pytest.mark.parametrize("path", [
    "resources/../status.json",       # traversal out of the declared dir
    "resources/../../secrets.txt",    # deeper traversal
    "/etc/passwd",                    # absolute
    "resources/./../design/spec/v1.json",
])
def test_ratchet_open_path_traversal_refused(path: str) -> None:
    """HIGH (two-agent review 2026-07-10): `resources/../status.json` passed the
    startswith check yet escaped to an engine-owned file. Traversal is now
    refused for both read and write."""
    for tmpl in ("def run(ctx):\n    return open({!r}).read()\n",
                 "def run(ctx):\n    open({!r}, 'w').write('x')\n"):
        code = tmpl.format(path)
        with pytest.raises(StaticCheckError, match="traversal|outside|contained"):
            static_check(code, ScaffoldManifest.from_dict(
                _manifest(reads=["resources/"], writes=["resources/"])))
    # a plain contained path still passes:
    static_check("def run(ctx):\n    return open('resources/x.txt').read()\n",
                 ScaffoldManifest.from_dict(_manifest(reads=["resources/"])))


def test_ratchet_vetted_dependency_must_be_declared() -> None:
    """MEDIUM (review): a vetted import that is NOT declared in the manifest is
    refused — else the approval card understates the dependency surface.
    W7b: the example is a package a delivered tool may import (pandas is now refused before this rule)."""
    with pytest.raises(StaticCheckError, match="not declared|dependencies"):
        static_check("import typing_extensions\ndef run(ctx):\n    return 1\n",
                     ScaffoldManifest.from_dict(_manifest(dependencies=[])))
    # declared → allowed:
    static_check("import typing_extensions\ndef run(ctx):\n    return 1\n",
                 ScaffoldManifest.from_dict(_manifest(dependencies=["typing_extensions"])))


# --------------------------------------------------------------------------- #
# Ratchet: §4.3 test composition
# --------------------------------------------------------------------------- #

def test_ratchet_happy_path_only_tests_refused(store, ws) -> None:
    with pytest.raises(ScaffoldError, match="4.3|refusal|>= 2"):
        scaffold_tool(store, ws, "lookup_order",
                      "def run(ctx):\n    return 1\n",
                      "def test_happy():\n    assert True\n", _manifest())


def test_ratchet_side_effecting_needs_idempotency_note(store, ws) -> None:
    tests_no_idem = ("def test_happy():\n    assert True\n\n"
                     "def test_rejects_bad():\n    assert True\n")
    with pytest.raises(ScaffoldError, match="idempot"):
        scaffold_tool(store, ws, "charge", "def run(ctx):\n    return 1\n",
                      tests_no_idem, _manifest(name="charge",
                                               side_effects=True))


def _register_ok(store, ws, vault, manifest_dict) -> dict:
    """Drive the FULL hardened pipeline to a registered record: scaffold →
    sandbox tests (gate) → confirm the approval hash (manifest+code+tests) →
    register."""
    from brain.ext.scaffold import approval_hash
    name = manifest_dict["name"]
    version = manifest_dict.get("version", 1)
    scaffold_tool(store, ws, name, "def run(ctx):\n    return 1\n",
                  GOOD_TESTS, manifest_dict)
    asyncio.run(run_sandbox_tests(FakeSandbox(), store, ws, name))
    h = approval_hash(store, ws, name, version)
    store.record_user_confirmation(
        ws, subject="tool", subject_ref=h, decision="confirm",
        request_id=f"rq-{name}")
    return register_tool(store, ws, name, vault=vault)


# (the p14 run's call 36, the p13l run's call 45): `io` for in-memory text is what an engineer writes to read a CSV string
# with the `csv` module; its in-memory classes are allowed and nothing of it that opens a file.
def test_d749_io_in_memory_text_passes_the_static_check() -> None:
    manifest = ScaffoldManifest.from_dict(_manifest())
    static_check("import csv\nimport io\ndef run(ctx, text):\n    return list(csv.DictReader(io.StringIO(text)))\n", manifest)
    static_check("from io import BytesIO, StringIO\ndef run(ctx, data):\n    return BytesIO(data).read(), StringIO('x')\n",
                 manifest)


@pytest.mark.parametrize("code", [
    "import io\ndef run(ctx):\n    return io.FileIO('/etc/passwd')\n",
    "import io\ndef run(ctx):\n    return io.open_code('/etc/passwd')\n",
    "import io as i\ndef run(ctx):\n    return i.open('/etc/passwd')\n",
    "from io import open\ndef run(ctx):\n    return open('/etc/passwd')\n",
    "from io import FileIO as F\ndef run(ctx):\n    return F('/etc/passwd')\n",
    "import io\nx = io\ndef run(ctx):\n    return x.open('/etc/passwd')\n",
    "import io\ndef run(ctx, f=io):\n    return f\n",
])
def test_d749_attack_io_that_opens_a_file_stays_refused(code: str) -> None:
    with pytest.raises(StaticCheckError, match="io"):
        static_check(code, ScaffoldManifest.from_dict(_manifest()))


class LocalSandbox:
    """Runs the runner's program in a local interpreter (offline; the program is the platform's and the test's own code)."""

    tier = SandboxTier.CONTAINER

    async def run(self, command, *, timeout_s=None) -> SandboxResult:
        import subprocess
        done = subprocess.run([sys.executable, "-I", *command[1:]], capture_output=True, text=True, timeout=60)
        return SandboxResult(exit_code=done.returncode, stdout=done.stdout, stderr=done.stderr)


def test_d749_the_runner_resolves_a_tests_import_of_its_own_tool(store, ws) -> None:
    """The p13l run's call 46: `from weekly_sales_facts import weekly_sales_facts` in the tests. Scaffolded (the checks accept
    it, the tool's own function) and run: the import resolves to the module the tests run in."""
    code = "def run(ctx):\n    return 1\n"
    tests = "from lookup_order import run\n\n\n" + GOOD_TESTS.replace("assert callable(run)", "assert run(None) == 1")
    scaffold_tool(store, ws, "lookup_order", code, tests, _manifest())
    out = asyncio.run(run_sandbox_tests(LocalSandbox(), store, ws, "lookup_order"))
    assert out["ok"] is True, out
