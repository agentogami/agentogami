"""RF-19 (review finding B3): what the designer's workbench may never become, checked in the code itself.

1. No host code treats the workbench as truth. A file the brain writes on the workbench lives in the task file store
   (`cap_tasks.files`), never the agent workspace, so it cannot be `status.json`, a spec, a report card or PROJECT.md; and no
   module that sets a gate, a phase, a report card, "live", the purpose or the project record reads the task file store or
   knows the workbench. Promotion goes only through typed tools and the client's cards (propose_domain_tool,
   propose_named_query, propose_skill, the build card).
2. Only the listed modules know the workbench at all, each for a reason.
3. The status line tells a person without the workbench scopes that there is none (Issue #112, a customer's designer
   holds neither tools.execute nor the task scopes, and the tools are not offered), and tells the owner its id and fixed scope.
4. A customer-facing built agent never gets it: compose refuses an EXECUTE tool unless the audience is internal (
   tests/kernel/compose/test_execution_audience.py), and the host makes a workbench only in a designer conversation (`brain:`
   or a fresh one), never in a built agent's `agent:` conversation (tests/kernel/runtime/test_workbench.py).
"""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]

# Modules whose output is a platform fact the client or the brain trusts: gates, phases, report cards, live, purpose, the
# project record, the build. None may read the task file store or know the workbench.
GATE_MODULES = sorted({*ROOT.glob("agentogami/hosts/quality_*.py"), *ROOT.glob("agentogami/hosts/golive*.py"),
                       *ROOT.glob("agentogami/hosts/brain_designer*.py"), *ROOT.glob("agentogami/hosts/buildspec_*.py"),
                       ROOT / "agentogami/hosts/project_record.py", ROOT / "agentogami/hosts/purpose_confirmation.py",
                       ROOT / "agentogami/hosts/needs_coverage.py", ROOT / "agentogami/hosts/autopilot.py",
                       ROOT / "agentogami/hosts/self_test_task.py", ROOT / "agentogami/hosts/improvement_task.py",
                       *(ROOT / "clients/brain/src/brain" / name for name in (
                           "phases.py", "project_record.py", "records.py", "kernel_facts.py", "facts.py", "build.py",
                           "build_destination.py", "proposal.py", "designer_destination.py"))})
FILE_STORE = re.compile(r"task_schema import[^\n]*\b(files|workspaces)\b|capabilities\.tasks\.(workspace|coding_files)\b"
                        r"|\bCodingFiles\(|\bWorkspace\(")
WORKBENCH = re.compile(r"capabilities\.tasks\.workbench|hosts\.workbench|\bworkbench_task_id\b|\bis_workbench\b")

# Every module that knows the workbench, and why.
KNOWS = {
    "agentogami/capabilities/tasks/workbench.py": "the fixed scope and the id",
    "agentogami/hosts/workbench.py": "the host makes the task and renders its status line",
    "agentogami/hosts/tasks.py": "the first workbench call of a designer conversation makes it",
    "agentogami/hosts/task_execution.py": "the fixed scope: refused, never asked",
    "agentogami/hosts/task_files.py": "files go under work/ only",
    "agentogami/hosts/run_code.py": "the bridge reaches only the workbench's file tools",
    "agentogami/hosts/task_sandbox.py": "the workbench's wall time; no skill scripts staged",
    "agentogami/hosts/task_controls.py": "an open workbench is not listed as background work",
    "agentogami/hosts/brain.py": "the status line",
    "agentogami/capabilities/tasks/adapter.py": "attach_task never links a workbench (review I1/I2)",
    "agentogami/hosts/task_resume_policy.py": "set_auto_resume is refused on the workbench (review I1)",
    "agentogami/capabilities/tasks/workspace.py": "the read tools need the host's link to a design conversation (review I2)",
    "agentogami/hosts/sandbox_outputs.py": "the list keeps the newest runs' outputs (review round 2 R4)",
    # WS-A: read only, never a gate, a phase or a report card (it is not a GATE_MODULE, and project_record.py stays one)
    "agentogami/hosts/project_files.py": "project_read lists work/ (names and sizes) and the pointer line counts its files",
    # WS-B: read only, the same way (the Resume block names the work-folder files where a workbench exists)
    "agentogami/hosts/brain_resume.py": "the Resume block lists the work/ file names, read only",
    # RF-18b (manager decision 1): try_draft is held to the workbench's own person rule: staff, a turn a person started
    "agentogami/hosts/draft_trial.py": "try_draft uses check_person and designer_workspace; it reads no workbench file",
    # The purity rule and where it is enforced (task_execution.py on the workbench); it reads no workbench file
    "agentogami/hosts/pure_tools.py": "what a pure tool is, whose tests the workbench runs with no card",
    # Which of the client's uploads a workbench run stages read-only under work/inputs/; it writes no workbench file
    "agentogami/hosts/workbench_inputs.py": "the client's uploads, staged read-only for a workbench run",
    # Ws_list on the person's own workbench adds the uploads a run stages; it writes no workbench file
    "agentogami/hosts/task_artifacts.py": "what ws_list on the workbench adds: the client's uploads a run stages",
    # Read only, never a gate: load_agent hands the folder's text to the designer's batch path, which checks it as any batch
    "agentogami/hosts/agent_folder_read.py": "load_agent reads the agent folder's files from the person's own workbench",
    # Read the person's own workbench, or write a try's transcript through its one writer
    "agentogami/hosts/agent_trial.py": "try_agent reads its conversation and attachments from the person's own workbench",
    "agentogami/hosts/try_files.py": "try_agent's transcript is written to work/tries/ through the tasks capability's own writer",
    "agentogami/hosts/brain_exam.py": "run_exam reads work/agent/exam.yaml from the person's own workbench",
}


def _source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_no_module_that_sets_a_platform_fact_reads_the_task_file_store_or_knows_the_workbench():
    assert len(GATE_MODULES) > 40   # the globs found the modules (a renamed folder must not make this pass empty)
    for path in GATE_MODULES:
        text = _source(path)
        assert not FILE_STORE.search(text), f"{path.relative_to(ROOT)} reads the task file store"
        assert not WORKBENCH.search(text), f"{path.relative_to(ROOT)} knows the workbench"


def test_only_the_listed_modules_know_the_workbench():
    found = {str(path.relative_to(ROOT)) for folder in ("agentogami", "clients")
             for path in (ROOT / folder).rglob("*.py")
             if "/tests/" not in str(path) and WORKBENCH.search(_source(path))}
    assert found == set(KNOWS), sorted(found ^ set(KNOWS))


def test_the_workbench_files_never_reach_the_agent_workspace():
    """The workbench's files are task files: the agent workspace's writer (brain/ext/workspace.py) never receives them, and
    the only mention of work/ there is RF-22's reserved convention row."""
    workspace = _source(ROOT / "clients/brain/src/brain/ext/workspace.py")
    assert not WORKBENCH.search(workspace) and not FILE_STORE.search(workspace)
    assert workspace.count('"work/"') == 1


def _invite_grant():
    """The production deployment's grant for an invited person (clients/brain/deploy/prod.yaml `invite_grant`), read from the
    file itself so a change to it is tested here (review I5: no hard-coded copy)."""
    import yaml
    deploy = yaml.safe_load((ROOT / "clients/brain/deploy/prod.yaml").read_text(encoding="utf-8"))
    found = []

    def walk(value):
        if isinstance(value, dict):
            if "invite_grant" in value:
                found.append(value["invite_grant"])
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
    walk(deploy)
    [grant] = found
    return grant


def test_the_status_line_names_the_id_and_fixed_scope_for_the_owner_and_no_workbench_for_a_customer():
    from agentogami.capabilities.tasks.workbench import workbench_task_id
    from agentogami.hosts.identity_registry import customer_scopes
    from agentogami.hosts.workbench import WORKBENCH_SCOPES, workbench_status
    owner = SimpleNamespace(client_id="c1", tenant_id="t1", subject_id="owner",
                            scopes=frozenset({"tools.read", "workspace.propose", *WORKBENCH_SCOPES}))
    task = workbench_task_id("c1", "t1", "owner", "ws_0123456789ab")
    line = workbench_status(owner, "ws_0123456789ab", None, staff=True)
    assert task in line and "empty: your first run_code or ws_write makes it" in line
    assert "need no card: no network, no credentials, no package installs, 120 seconds a run" in line
    assert "(ready)" in workbench_status(owner, "ws_0123456789ab", "open", staff=True)
    # Review I1: nobody is blamed; only what is true (it runs nothing now).
    stopped = workbench_status(owner, "ws_0123456789ab", "stopped", staff=True)
    assert "(stopped, so it runs nothing now: work it out without running code)" in stopped and "client" not in stopped
    none = "No workbench runs or writes for this person: work it out without running code."
    # Review M4: a Chat-mode run is not offered the tools, so it gets no line at all.
    assert workbench_status(owner, "ws_0123456789ab", "open", staff=True, chat=True) is None
    # RF-21: a turn the autopilot window started by itself hears there is none in this turn.
    assert workbench_status(owner, "ws_0123456789ab", "open", staff=True, woken=True) == (
        "No workbench runs or writes in this turn: the platform started it by itself. Reading the files already there with "
        "ws_read and ws_list still works.")
    # Review I5: holding every scope is not enough; a person who is not client staff hears there is none.
    assert workbench_status(owner, "ws_0123456789ab", "open", staff=False) == none
    # An invited customer who may build (prod.yaml invite_grant + CUSTOMER_JOURNEY_SCOPES): no execute, no task scopes.
    grant = _invite_grant()
    assert grant["client_staff"] is False
    customer = SimpleNamespace(client_id="c1", tenant_id="t1", subject_id="customer",
                               scopes=frozenset(customer_scopes(grant["scopes"])))
    assert not WORKBENCH_SCOPES <= customer.scopes
    assert workbench_status(customer, "ws_0123456789ab", None, staff=grant["client_staff"]) == none


def test_the_workbench_tools_need_scopes_a_customer_does_not_hold():
    """Tools.execute stays closed for customers; the workbench tools declare it (or the task scopes), so a customer's
    designer run is not offered them (the real prod.yaml invite_grant). Even with those scopes, a person who is not client staff
    is refused on every workbench call (review I5; tests/kernel/runtime/test_workbench.py). Opening the workbench to customers is
    a decision for the owner (RF-19 report)."""
    from types import SimpleNamespace as NS
    from agentogami.capabilities.exec.runner import make_code_tool, make_tool
    from agentogami.capabilities.tasks.coding_files import make_tools
    from agentogami.hosts.identity_registry import customer_scopes
    customer = set(customer_scopes(_invite_grant()["scopes"]))
    specs = [make_code_tool(timeout_s=60.0).spec, make_tool(timeout_s=60.0).spec,
             *(binding.spec for binding in make_tools(NS(), artifacts=NS(), idempotency_window_s=600.0))]
    for spec in specs:
        assert not set(spec.scopes) <= customer, spec.name
