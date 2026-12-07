"""Ws_write takes several files in one call (`files`, a list of {path, content}), all or nothing.

Measured (folder_probe, 2026-11-26): the designer wrote one file per answer whatever the prompt said, and 2 to 4 files in one call
once ws_write took `files`. Each file of the call keeps every check of the single form (path confinement, the literal-credential
check, the size, 's "changed since this run last saw it"); one refused file refuses the whole call, nothing is written, and
the refusal names each refused file and its cause. The single form is unchanged.
"""
import pytest
from pydantic import ValidationError

from agentogami.capabilities.tasks.workspace import MAX_WRITE_BYTES, MAX_WRITE_FILES, _WriteInput
from agentogami.contracts import GuardViolation
from agentogami.hosts.task_files import TaskFilePreflight
from agentogami.testing.conformance.composition import assembled, migrate
from agentogami.testing.fixture_harness import fixture_setup
from agentogami.testing.tasks import fixture_client

TOKEN = "sk_live_" + "x" * 32   # synthetic credential detector input, never a secret
FOLDER = [{"path": "agent/agent.yaml", "content": "name: Weekly figures\n"},
          {"path": "agent/instructions.md", "content": "Answer from the weekly file.\nSay the week.\n"},
          {"path": "agent/tools/weekly.py", "content": "def weekly(rows):\n    return len(rows)\n"}]


def _refusal(value):
    with pytest.raises(ValidationError) as caught:
        _WriteInput.model_validate(value)
    return str(caught.value)


# --- the arguments: the files form validates, its attacks refuse the whole call --------------------------------------------------

def test_a_call_with_files_validates_and_the_single_form_still_does():
    assert [item.path for item in _WriteInput.model_validate({"files": FOLDER}).files] == [item["path"] for item in FOLDER]
    single = _WriteInput.model_validate({"path": "a.txt", "content": "x"})
    assert (single.path, single.content, single.files) == ("a.txt", "x", None)


@pytest.mark.parametrize("value,cause", [
    ({"path": "a.txt", "content": "x", "files": FOLDER}, "not both"),
    ({"task": "t"}, "files"),
    ({"files": []}, "at least one"),
    ({"files": [FOLDER[0], {**FOLDER[1], "path": "Agent/Agent.yaml"}]}, "appears twice"),
    ({"files": [{"path": f"f{n}.txt", "content": "x"} for n in range(51)]}, "at most 50"),
], ids=["both-forms", "neither-form", "empty-list", "same-path-twice", "too-many"])
def test_a_call_with_both_forms_neither_or_a_bad_list_is_refused_with_its_cause(value, cause):
    assert cause in _refusal(value)


def test_a_dotdot_path_in_one_file_refuses_the_whole_call_naming_that_file():
    text = _refusal({"files": [FOLDER[0], {"path": "agent/../../etc/passwd", "content": "x"}, FOLDER[2]]})
    assert "nothing was written" in text and "file 2" in text and "relative path" in text
    assert "etc/passwd" not in text   # a refused path is named by its place, never repeated


def test_a_literal_credential_in_one_file_refuses_the_whole_call_naming_its_file_and_line():
    text = _refusal({"files": [FOLDER[0], {"path": "agent/settings.py", "content": f"x = 1\nKEY = '{TOKEN}'\n"}]})
    assert "agent/settings.py: line 2 looks like a credential value" in text and "nothing was written" in text
    assert TOKEN not in text and "agent/agent.yaml" not in text   # only the refused file is named


def test_the_files_of_one_call_hold_at_most_the_bytes_one_file_may():
    half = "x" * (MAX_WRITE_BYTES // 2 + 1)
    assert "together" in _refusal({"files": [{"path": "a.txt", "content": half}, {"path": "b.txt", "content": half}]})
    assert (MAX_WRITE_FILES, MAX_WRITE_BYTES) == (50, 25 * 1024 * 1024)


# --- 's evidence: a multi-file write is this run's own write of each of its paths --------------------------------------------

ROW = {"file_id": "immutable-a", "files_revision": 3, "sha256": "a" * 64, "size": 21}


def _several_written(paths, *, revision=3):
    args = {"task": "t", "files": [{"path": path, "content": "x"} for path in paths]}
    result = {"files_revision": revision, "files": [{"path": path, "sha256": "a" * 64 if path == "agent/agent.yaml" else "c" * 64,
                                                     "size": 21, "files_revision": revision} for path in paths]}
    return [{"idx": 1, "payload": {"kind": "response", "parts": [{"part_kind": "tool-call", "tool_name": "ws_write",
                                                                  "tool_call_id": "w1", "args": args}]}},
            {"idx": 2, "payload": {"kind": "request", "parts": [{"part_kind": "tool-return", "tool_name": "ws_write",
                                                                 "tool_call_id": "w1", "content": result}]}}]


def test_a_multi_file_write_is_the_runs_sighting_of_each_of_its_files():
    rows = _several_written(["agent/agent.yaml", "agent/instructions.md"])
    proof = TaskFilePreflight(None).last_seen(rows, "t", "agent/agent.yaml", ROW)
    assert [source["idx"] for source in proof] == [1, 2]
    assert TaskFilePreflight(None).last_seen(rows, "t", "agent/other.md", ROW) == []


def test_a_file_of_a_multi_file_write_changed_since_by_someone_else_is_refused():
    rows = _several_written(["agent/agent.yaml", "agent/instructions.md"])
    with pytest.raises(GuardViolation, match="changed since you last read or wrote it"):
        TaskFilePreflight(None).last_seen(rows, "t", "agent/agent.yaml", {**ROW, "sha256": "b" * 64, "files_revision": 5})


# --- through dispatch and the host, on Postgres -------------------------------------------------------------------------------

def _drive(pg_schema, body):
    from contextlib import ExitStack
    from agentogami.testing import tasks
    from agentogami.testing.lost_response import _checked_contributions
    from agentogami.testing.task_fixture import TaskLostResponseFixture
    migrate(pg_schema)
    with assembled(fixture_client(), pg_schema) as composition:
        harness = tasks.harness_for(composition, pg_schema)

        async def scenario(kernel):
            surface = kernel.composer._assembled_surface(kernel.spec_ref)
            fence = kernel.composer._tasks.mutation_fence(surface.registry, kernel.composer._conditional_approval_defaults)
            with ExitStack() as stack:
                for fixture in surface.fixtures:
                    if type(fixture) is TaskLostResponseFixture:
                        stack.enter_context(fixture_setup(fixture, units=kernel.host.units, fence=fence,
                            artifacts=kernel.host.artifacts, artifact_fence=kernel.runtime.fence))
                await body(harness, kernel)
        with _checked_contributions(composition):
            harness._drive(scenario)


async def _task(harness, kernel, session):
    from uuid import uuid4
    from agentogami.testing import tasks
    create = await tasks.admit(harness, kernel, (("create_task", dict(tasks.CREATE)),), session=session, key=uuid4().hex)
    await tasks.execute(harness, kernel, create)
    return (await tasks.rows(kernel, harness))["tasks"][0]["task_id"]


async def _run(harness, kernel, session, script):
    from uuid import uuid4
    from sqlalchemy import select
    from agentogami.kernel.state import tables
    from agentogami.testing import tasks
    run = await tasks.admit(harness, kernel, script, session=session, key=uuid4().hex)
    await tasks.execute(harness, kernel, run)
    async with kernel.host.engine.connect() as conn:
        operations = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run)
                                         .order_by(tables.operations.c.created_at))).mappings().all()
        parts = [part for payload in (await conn.execute(select(tables.messages.c.payload).where(
            tables.messages.c.run_id == run).order_by(tables.messages.c.idx))).scalars() for part in payload.get("parts", [])]
    return operations, parts


@pytest.mark.postgres
def test_a_whole_folder_is_one_operation_one_revision_and_the_next_edit_needs_no_read(pg_schema):
    from agentogami.testing import tasks

    async def body(harness, kernel):
        session = "d761-folder"
        task = await _task(harness, kernel, session)
        sent = {"task": task, "files": FOLDER}
        operations, parts = await _run(harness, kernel, session, (
            ("ws_write", sent),
            ("ws_edit", {"task": task, "path": "agent/instructions.md", "old": "Say the week.", "new": "Say the week first."}),
            ("ws_write", {"task": task, "path": "agent/agent.yaml", "content": "name: Weekly figures v2\n"})))
        assert [row["tool"] for row in operations] == ["ws_write", "ws_edit", "ws_write"], operations
        assert [row["status"] for row in operations] == ["succeeded"] * 3, operations
        assert operations[0]["args"] == sent   # the stored arguments are what the model sent
        for path in (item["path"] for item in FOLDER):
            assert path in operations[0]["resource_key"]
        written = next(part["content"] for part in parts if part.get("part_kind") == "tool-return")
        assert [item["path"] for item in written["files"]] == [item["path"] for item in FOLDER], written
        assert all("replaced" not in item for item in written["files"]) and written["files_revision"] == 1
        replaced = [part["content"] for part in parts if part.get("part_kind") == "tool-return"][2]
        assert replaced["replaced"] == "an existing file of 1 lines", replaced
        data = await tasks.rows(kernel, harness)
        first = [row for row in data["files"] if row["files_revision"] == 1]
        assert sorted(row["path"] for row in first) == sorted(item["path"] for item in FOLDER)
        assert len({row["write_key"] for row in first}) == 1 and len(data["files"]) == 5
    _drive(pg_schema, body)


@pytest.mark.postgres
@pytest.mark.parametrize("attack", ["dotdot", "credential"])
def test_one_bad_file_writes_nothing_and_the_call_names_it(pg_schema, attack):
    from agentogami.testing import tasks

    async def body(harness, kernel):
        session = "d761-bad-" + attack
        task = await _task(harness, kernel, session)
        bad = ({"path": "../outside.txt", "content": "x"} if attack == "dotdot" else
               {"path": "agent/settings.py", "content": f"KEY = '{TOKEN}'\n"})
        operations, parts = await _run(harness, kernel, session, (("ws_write", {"task": task, "files": [*FOLDER, bad]}),))
        assert operations == [] and (await tasks.rows(kernel, harness))["files"] == []
        retries = [part for part in parts if part.get("part_kind") == "retry-prompt"]
        assert len(retries) == 1 and "nothing was written" in str(retries[0]["content"])
        assert ("file 4" if attack == "dotdot" else "agent/settings.py: line 1") in str(retries[0]["content"])
        assert TOKEN not in str(retries)
    _drive(pg_schema, body)


@pytest.mark.postgres
def test_a_file_changed_by_someone_else_since_the_run_wrote_it_refuses_the_whole_call(pg_schema):
    from uuid import uuid4
    from sqlalchemy import insert, select, update
    from agentogami.contracts import Scope
    from agentogami.hosts.task_schema import files, workspaces
    from agentogami.testing import tasks

    async def body(harness, kernel):
        session = "d761-changed"
        task = await _task(harness, kernel, session)
        preflight = kernel.composer._tasks.file_preflight
        original = preflight.prepare
        changed = []

        async def someone_else_changes_agent_yaml():
            async with kernel.host.engine.begin() as conn:
                state = (await conn.execute(select(workspaces).where(workspaces.c.task_id == task))).mappings().one()
                old = (await conn.execute(select(files).where(files.c.file_id == state["manifest"]["agent/agent.yaml"]))
                       ).mappings().one()
                blob = await kernel.host.artifacts.put(Scope(client_id=harness.client_id, tenant_id=harness.principal.tenant_id),
                                                       b"name: changed by run_code\n", "text/plain")
                row = {**old, "file_id": "other-" + uuid4().hex, "files_revision": state["files_revision"] + 1,
                       "write_key": "other-" + uuid4().hex, "blob_name": blob.name, "sha256": blob.sha256, "size": blob.size}
                await conn.execute(insert(files).values(**row))
                await conn.execute(update(workspaces).where(workspaces.c.task_id == task).values(
                    manifest={**state["manifest"], "agent/agent.yaml": row["file_id"]},
                    files_revision=row["files_revision"], revision=state["revision"] + 1))

        async def preparation(unit, run, args, tool):
            if tool == "ws_write" and any(item["path"] == "agent/new.md" for item in args.get("files") or ()) and not changed:
                changed.append(True)
                await someone_else_changes_agent_yaml()
            return await original(unit, run, args, tool)
        preflight.prepare = preparation
        try:
            operations, parts = await _run(harness, kernel, session, (
                ("ws_write", {"task": task, "files": FOLDER}),
                ("ws_write", {"task": task, "files": [{"path": "agent/new.md", "content": "new\n"},
                                                      {"path": "agent/agent.yaml", "content": "name: mine\n"}]})))
        finally:
            preflight.prepare = original
        assert changed and [row["status"] for row in operations] == ["succeeded"], operations
        refusal = [part for part in parts if part.get("part_kind") == "tool-return"][1]["content"]
        assert "nothing was written" in str(refusal) and "agent/agent.yaml: The file changed since you last read" in str(refusal)
        assert "agent/new.md" not in str(refusal)   # only the refused file is named
        data = await tasks.rows(kernel, harness)
        assert "agent/new.md" not in {row["path"] for row in data["files"]}
    _drive(pg_schema, body)
