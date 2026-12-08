"""04.41: execute the retained Tasks callbacks against their real namespace.

Hermes' shared conformance pattern owner-scoped durable effects.
Only explicit offline actors/requests are supplied; declarations grant nothing.
"""
from contextlib import ExitStack
from uuid import uuid4

from pydantic_ai.messages import ToolReturnPart
from sqlalchemy import select

from agentogami.contracts import RunStatus
from agentogami.testing import tasks
from agentogami.testing.task_fixture import TaskLostResponseFixture
from agentogami.testing.fixture_harness import fixture_setup


def _check_fixture_control(before, after, *, runs, client_id, tenant_id, budget_keys):
    """Check each actual run with the existing rules; retain every other row."""
    from agentogami.testing.conformance.capabilities import RUN_BOOKKEEPING, check_control_changes
    remaining = [dict(before), dict(after)]
    for run_id in runs:
        pair = []
        for snapshot in remaining:
            owned = {}
            for name in RUN_BOOKKEEPING:
                if name in snapshot:
                    owned[name] = {key: row for key, row in snapshot[name].items()
                                   if row.get("run_id") == run_id}
                    snapshot[name] = {key: row for key, row in snapshot[name].items()
                                      if row.get("run_id") != run_id}
            pair.append(owned)
        check_control_changes(*pair, run_id=run_id, client_id=client_id, tenant_id=tenant_id)
    check_control_changes(*remaining, run_id=runs[0], client_id=client_id,
                          tenant_id=tenant_id, budget_keys=budget_keys)


def tasks_tool_names(*, todo: bool = True) -> set[str]:
    """The tools the tasks capability offers: every one, or without todo_write when its config's `todo_tool` is false."""
    names = {"create_task", "attach_task", "read_task", "list_tasks", "revise_task", "todo_write", "set_task_state",
             "ws_write", "ws_read", "ws_list", "ws_edit", "ws_grep", "ws_glob", "set_auto_resume"}
    return names if todo else names - {"todo_write"}


def check_tasks_conformance(composition, schema):
    from agentogami.testing.conformance.capabilities import CapabilityEvidence, schema_rows
    from agentogami.testing.lost_response import _checked_contributions, registered_fixtures
    # The kit follows the capability's own configuration: with `todo_tool` false (the brain at p13) the tasks capability
    # offers no todo_write, so the exact set is the full one without it, and its phase and lost-response proof do not run
    todo = (composition.client.spec.capabilities.get("tasks") or {}).get("todo_tool", True) is not False
    names = tasks_tool_names(todo=todo)
    assert {tool.name for tool in composition.bindings
            if composition.capability_of.get(tool.name) == "tasks"} == names
    registered_fixtures(composition)
    harness = tasks.harness_for(composition, schema)

    async def scenario(kernel):
        surface = kernel.composer._assembled_surface(kernel.spec_ref)
        fence = kernel.composer._tasks.mutation_fence(surface.registry, kernel.composer._conditional_approval_defaults)
        with ExitStack() as stack:
            for fixture in surface.fixtures:
                if type(fixture) is TaskLostResponseFixture:
                    stack.enter_context(fixture_setup(fixture, units=kernel.host.units, fence=fence,
                                                     artifacts=kernel.host.artifacts, artifact_fence=kernel.runtime.fence))
            task_id = None
            completed = []
            writes = {}
            budget_keys = set()
            before = await schema_rows(kernel.host.engine)
            session = "task-conformance-" + uuid4().hex
            for phase in tuple(phase for phase in ("create", "attach-read-list", "workspace", "workspace-update", "coding", "revise",
                                                   "todos", "state", "automation") if todo or phase != "todos"):
                if phase == "create":
                    script = (("create_task", dict(tasks.CREATE)),)
                elif phase == "attach-read-list":
                    session += "-attached"
                    script = (("attach_task", {"task": task_id, "session": session}),
                              ("read_task", {"task": task_id}), ("list_tasks", {}))
                elif phase.startswith("workspace"):
                    base_hash = None if phase == "workspace" else data["files"][0]["sha256"]
                    script = (("ws_write", {"task": task_id, "path": "note.txt", "base_hash": base_hash,
                        "content": "Workspace conformance " + phase}),
                        ("ws_read", {"task": task_id, "path": "note.txt"}), ("ws_list", {"task": task_id}))
                    if phase=="workspace-update":
                        script=(("ws_read",{"task":task_id,"path":"note.txt"}),)+script
                elif phase=="coding":
                    script=(("ws_read",{"task":task_id,"path":"note.txt"}),
                        ("ws_edit",{"task":task_id,"path":"note.txt","old":"workspace-update","new":"edited","replace_all":False}),
                        ("ws_grep",{"task":task_id,"pattern":"Workspace"}),
                        ("ws_glob",{"task":task_id,"pattern":"**/*.txt"}))
                elif phase == "revise":
                    script = (("revise_task", {"task": task_id, "expected_revision": 0,
                        "constraints": ["Clarified report constraint."], "done_criteria": ["The requested report is ready."],
                        "reason": "Clarify the original report request", "source_message": task["source_message"]}),)
                elif phase == "todos":
                    script = (("todo_write", {"task": task_id,
                        "todos": [{"id": "a", "content": "draft report", "status": "pending"}]}),)
                elif phase == "automation":
                    script = (("set_auto_resume", {"task": task_id, "expected_revision": 2, "on": False, "resume_cap": 0}),)
                else:
                    script = (("set_task_state", {"task": task_id, "expected_revision": 1, "state": "active", "reason": "begin"}),)
                run_id = await tasks.admit(harness, kernel, script, session=session, key=uuid4().hex)
                await tasks.execute(harness, kernel, run_id)
                result = await kernel.runtime.result(run_id, harness.principal)
                assert result.status is RunStatus.COMPLETED, result
                inspection = await kernel.runtime.inspect(run_id, harness.operator)
                assert inspection.run.principal == harness.principal
                data = await tasks.rows(kernel, harness)
                assert len(data["tasks"]) == len(data["todos"]) == 1
                task = data["tasks"][0]
                if task_id is None:
                    task_id = task["task_id"]
                    source = task["source_message"]
                    assert source["run_id"] == run_id and source["idx"] == 0
                    from agentogami.kernel.state import tables
                    async with kernel.host.engine.connect() as connection:
                        payload = (await connection.execute(select(tables.messages.c.payload).where(
                            tables.messages.c.run_id == run_id, tables.messages.c.idx == source["idx"]))).scalar_one()
                    assert payload["parts"][source["part"]]["content"] == tasks.OBJECTIVE
                assert task["task_id"] == task_id and task["objective"] == tasks.OBJECTIVE
                assert task["owner_subject_id"] == harness.principal.subject_id
                assert data["todos"][0]["items"] == ([{"id": "a", "content": "draft report", "status": "pending"}]
                    if todo and phase in {"todos", "state", "automation"} else [])
                assert len(data["links"]) == (1 if phase == "create" else 2)
                if phase.startswith("workspace") or phase=="coding":
                    revision = 1 if phase == "workspace" else 3 if phase=="coding" else 2
                    assert len(data["files"]) == revision and len(data["workspaces"]) == 1
                    index = data["workspaces"][0]
                    latest = next(row for row in data["files"] if row["files_revision"] == revision)
                    assert index["files_revision"] == revision and index["manifest"] == {"note.txt": latest["file_id"]}
                    assert latest["path"] == "note.txt" and latest["write_key"]
                    from agentogami.contracts import BlobRef
                    ref = BlobRef(name=latest["blob_name"], sha256=latest["sha256"], size=latest["size"])
                    expected=("Workspace conformance edited" if phase=="coding" else
                        next(args["content"] for name,args in script if name=="ws_write"))
                    assert (await kernel.host.artifacts.open(ref)).decode("utf-8") == expected
                budget_keys.update((key.kind.value, key.key, key.period,
                    "*" if key.kind.value == "deployment" else harness.principal.tenant_id)
                    for key in kernel.budget.scope_keys(inspection.run))
                writes[run_id] = next((name,args) for name,args in script if name not in {
                    "ws_read","ws_list","ws_grep","ws_glob","read_task","list_tasks"})
                completed.append(run_id)
            assert task["revision"] == 2 and task["state"] == "active"
            assert task["constraints"] == ["Clarified report constraint."]
            assert task["done_criteria"] == ["The requested report is ready."]
            assert data["todos"][0]["revision"] == (1 if todo else 0)
            # Exercise the bootstrap-bound union, including old file revisions.
            # A query failure must leave both referenced history and orphan bytes.
            from datetime import datetime, timedelta, timezone
            from agentogami.contracts import Scope
            from sqlalchemy import text
            from sqlalchemy.exc import ProgrammingError
            raw = kernel.host.artifacts
            orphan = await raw.put(Scope(client_id=harness.client_id, tenant_id=harness.principal.tenant_id),
                                   b"Uncommitted orphan.", "text/plain")
            cutoff = datetime.now(timezone.utc) + timedelta(days=1)
            physical = kernel.host.engine.sync_engine.get_execution_options()["schema_translate_map"]["cap_tasks"]
            quote = kernel.host.engine.dialect.identifier_preparer.quote
            async with kernel.host.engine.begin() as conn:
                await conn.execute(text(f"ALTER TABLE {quote(physical)}.files RENAME TO files_unavailable"))
            try:
                try:
                    await raw.collect_unreferenced(cutoff)
                except ProgrammingError:
                    pass
                else:
                    raise AssertionError("task reference query failure must stop all collection")
                assert await raw.open(orphan) == b"Uncommitted orphan."
            finally:
                async with kernel.host.engine.begin() as conn:
                    await conn.execute(text(f"ALTER TABLE {quote(physical)}.files_unavailable RENAME TO files"))
            assert await raw.collect_unreferenced(cutoff) == 1
            assert len(list(raw.root.iterdir())) == 3, "current and old committed file bytes must survive collection"
            after = await schema_rows(kernel.host.engine)
            # The fixture includes every run (nine; eight without todo_write). Only their exact task and
            # dispatch deltas are removed; all foreign rows remain checked.
            for name, expected in (("tasks", 1), ("todos", 1), ("links", 2), ("mutation_receipts", 4 if todo else 3),
                                   ("workspaces", 1), ("files", 3)):
                logical = "cap_tasks." + name
                assert logical in before and logical in after, "capability namespace absent from whole-schema census"
                old, new = before[logical], after[logical]
                added = set(new) - set(old)
                assert not set(old) - set(new) and len(added) == expected, logical
                for key in added:
                    row = new[key]
                    assert (row["client_id"], row["tenant_id"], row["task_id"]) == (
                        harness.client_id, harness.principal.tenant_id, task_id)
                after[logical] = {key: row for key, row in new.items() if key not in added}
            old, new = before["operations"], after["operations"]
            added = set(new) - set(old)
            assert not set(old) - set(new) and len(added) == (9 if todo else 8)
            assert {new[key]["run_id"] for key in added} == set(completed)
            for key in added:
                row = new[key]
                tool, args = writes[row["run_id"]]
                assert (row["client_id"], row["tenant_id"], row["tool"], row["status"]) == (
                    harness.client_id, harness.principal.tenant_id, tool, "succeeded")
                assert row["args"] == args
                assert any(item[4].prepared.op_id == row["op_id"]
                           and item[4].idempotency_key == row["idempotency_key"] for item in redemptions)
            # A client whose policy asks for approval of a task write (the brain's create_task and revise_task) has
            # exactly one consumed approval, decided by the offline reviewer, for each such write run; a fixture
            # without approval rules has none. Every other approval row stays in the control check.
            asked = {run_id for run_id, (tool, _) in writes.items() if tool in composition.client.spec.policy.approvals}
            old_approvals, new_approvals = before["approvals"], after["approvals"]
            granted = set(new_approvals) - set(old_approvals)
            assert not set(old_approvals) - set(new_approvals) and len(granted) == len(asked), "unexpected task approvals"
            operations = {new[key]["run_id"]: new[key] for key in added}
            for key in granted:
                row = new_approvals[key]
                assert (row["client_id"], row["tenant_id"]) == (harness.client_id, harness.principal.tenant_id)
                assert row["run_id"] in asked and row["status"] == "consumed" and row["decided_by"] == "reviewer-1"
                assert (row["op_id"], row["approval_id"], row["digest"]) == (
                    operations[row["run_id"]]["op_id"], operations[row["run_id"]]["approval_id"],
                    operations[row["run_id"]]["digest"])
            assert {new_approvals[key]["run_id"] for key in granted} == asked, "task approval census differs"
            after["approvals"] = {key: row for key, row in new_approvals.items() if key not in granted}
            after["operations"] = {key: row for key, row in new.items() if key not in added}
            _check_fixture_control(before, after, runs=completed, client_id=harness.client_id,
                                   tenant_id=harness.principal.tenant_id, budget_keys=frozenset(budget_keys))
            return completed

    with _checked_contributions(composition) as redemptions:
        runs = harness._drive(scenario)
    body = []
    for run_id in runs:
        view = harness.tool_census(run_id)
        for message in view.messages:
            for part in message.parts:
                if isinstance(part, ToolReturnPart) and part.tool_name in names:
                    assert any(item[2] == part.tool_name and item[4].prepared.call_key[0] == run_id
                               for item in redemptions), "task body lacks a redeemed production token"
                    if part.tool_name in {"read_task", "list_tasks"}:
                        assert tasks.OBJECTIVE in str(part.content), "task read returned no owned persisted objective"
                    elif part.tool_name == "ws_read":
                        assert "Workspace conformance" in str(part.content), "workspace read returned no persisted bytes"
                    elif part.tool_name == "ws_list":
                        assert "note.txt" in str(part.content), "workspace list omitted committed file"
                    elif part.tool_name in {"ws_grep","ws_glob"}:
                        assert "note.txt" in str(part.content), "coding search omitted committed file"
                    body.append(part.tool_name)
    # Nineteen task bodies, one of them todo_write's; eighteen when the tool is not offered.
    assert set(body) == names and len(body) == (19 if todo else 18), body
    return CapabilityEvidence("tasks", runs[-1], sum(len(harness.model_census(run).http_requests) for run in runs),
                              tuple(body), ("census", "scoped persisted rows", "control isolation"))
