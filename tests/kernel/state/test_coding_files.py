"""04.48: coding reads/search use the actual guarded workspace manifest."""
from datetime import timedelta
from pathlib import Path

import pytest

from agentogami.adapters.artifacts import FilesystemArtifactStore
from agentogami.kernel.state import SqlUnitOfWorkFactory, namespaces as ns
from test_capability_namespaces import call, deps_for, runtime
from test_task_schema import running, store_for, task_values

pytestmark = pytest.mark.postgres


def _coding():
    import agentogami
    assert (Path(agentogami.__file__).parent / "capabilities/tasks/coding_files.py").is_file(), (
        "04.48 coding file tools must use the authoritative guarded workspace")
    from agentogami.capabilities.tasks.coding_files import CodingFiles
    return CodingFiles


def test_coding_file_tool_precautions_real_manifest_search_and_read_caps(state_db, tmp_path):
    from agentogami.hosts.task_artifacts import GuardedTaskArtifacts, task_artifact_names
    from agentogami.capabilities.tasks.workspace import WorkspaceRefused
    owner = running(state_db)
    coding = _coding()
    async def scenario(engine):
        units = SqlUnitOfWorkFactory(engine)
        raw = FilesystemArtifactStore(tmp_path/"files", client_id="c1", referenced=task_artifact_names(units,"c1"))
        guard = GuardedTaskArtifacts(raw, units=units, fence=runtime(units,owner["deadline"]-timedelta(days=1)).fence)
        store = store_for(engine,owner)
        files = coding(store,artifacts=guard)
        with call(ns,deps_for(owner)):
            async with store.transaction() as tx: await tx.insert("tasks",task_values(creation="coding-source"))
            await files.workspace.write_many("task-a",{
                "notes.txt":{"content":"match\n"*500}, "many.txt":{"content":"line\n"*3000},
                ".gitignore":{"content":"ignored/\n*.log\n!keep.log\n"},
                "ignored/secret.txt":{"content":"match should be ignored"},
                "ordinary.log":{"content":"match excluded"}, "keep.log":{"content":"match retained"},
                "nested/.gitignore":{"content":"private.txt\n"},
                "nested/private.txt":{"content":"match excluded nested"},
                "nested/public.txt":{"content":"match nested"},
                ".env":{"content":"ordinary but approval-gated text"}},write_key="coding-seed")
            page = await files.read("task-a","many.txt")
            assert page["next_offset"] == 2001 and len(page["content"].splitlines()) == 2000
            assert page["file_id"] and page["sha256"] and page["files_revision"] == 1
            result = await files.grep("task-a","match")
            assert len(result["matches"]) == 100 and result["truncated"] is True
            assert all(row["path"] not in {"ordinary.log","ignored/secret.txt","nested/private.txt",".env"}
                       for row in result["matches"])
            paths = (await files.glob("task-a","**/*"))["paths"]
            assert "keep.log" in paths and "nested/public.txt" in paths and "notes.txt" in paths
            assert not {"ordinary.log","ignored/secret.txt","nested/private.txt",".env"} & set(paths)
            missing = await files.read("task-a","note.txt")
            assert missing["kind"] == "missing" and "notes.txt" in missing["suggestions"]
            await files.workspace.write_many("task-a",{f"indexed/{i:03}.txt":{"content":"indexed value"}
                for i in range(101)},write_key="coding-hundred-plus")
            assert len(await files.workspace.list("task-a"))==111,"logical current manifest must remain complete"
            globbed=await files.glob("task-a","indexed/*.txt")
            assert len(globbed["paths"])==100 and globbed["truncated"] is True
            found=await files.grep("task-a","indexed",glob="indexed/*.txt")
            assert len(found["matches"])==100 and found["truncated"] is True
            # A cut search says how much was left out and how to see the rest (narrow the pattern, the folder or the file type)
            assert globbed["total"]==101 and "first 100 of 101 paths" in globbed["note"]
            assert "1 more not shown" in globbed["note"] and "Narrow the pattern" in globbed["note"]
            assert "first 100 matches" in found["note"] and "more were left out" in found["note"]
            assert "Narrow the pattern" in found["note"] and "set glob" in found["note"]
            # A search that fits says nothing extra
            assert await files.glob("task-a","notes.txt")=={"paths":["notes.txt"],"truncated":False}
            one=await files.grep("task-a","match nested",glob="nested/*.txt")
            assert one["truncated"] is False and "note" not in one
            for path in ("../escape", "C:/escape", "a\\b", "a/../b"):
                with pytest.raises(WorkspaceRefused):
                    await files.glob("task-a",path)
    state_db.run(scenario)
