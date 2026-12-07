"""W8: coding aids. After ws_write and ws_edit of a .py or .json file the result carries any syntax error with
its line (the write still happens), and ws_edit takes several edits in one call, applied in order, all or nothing.

Reference: hermes-agent@0a374d16 tools/file_operations_lint.py (`_lint_python_inproc` ast.parse, `_lint_json_inproc`; the
post-write lint is non-blocking for Python) and opencode tool/apply_patch.ts / Hermes tools/patch_parser.py (one call, many
edits). The expected texts are literals.
"""
import pytest
from pydantic import ValidationError

from agentogami.capabilities.tasks import file_text

GOOD_PY = "def total(items):\n    return sum(i.price for i in items)\n"


@pytest.mark.parametrize("path,text,expected", [
    ("a.py", GOOD_PY, None),
    ("a.py", "def total(items:\n    return 1\n", "SyntaxError: '(' was never closed (line 1, column 10)"),
    ("pkg/b.py", "x = 1\nif x\n    pass\n", "SyntaxError: expected ':' (line 2, column 5)"),
    ("c.json", '{"a": 1}\n', None),
    ("c.json", '{"a": 1,\n "b": }\n', "JSONDecodeError: Expecting value (line 2, column 7)"),
    ("notes.md", "def broken(:\n", None),           # only .py and .json are checked
    ("A.PY", "def broken(:\n", "SyntaxError: invalid syntax (line 1, column 12)"),
])
def test_syntax_of_a_py_or_json_file_is_reported_with_its_line(path, text, expected):
    assert file_text.check_syntax(path, text) == expected


def test_a_pathological_file_is_not_a_crash():
    assert file_text.check_syntax("deep.py", "(" * 500000 + "\n") is not None
    assert file_text.check_syntax("nul.py", "x = 1\x00\n") is not None


def test_edit_input_takes_old_and_new_or_a_list_of_edits_and_never_both_or_neither():
    from agentogami.capabilities.tasks.coding_files import EditInput
    one = EditInput.model_validate({"task": "t", "path": "a.py", "old": "a", "new": "b"})
    assert one.edits is None and one.old == "a"
    many = EditInput.model_validate({"task": "t", "path": "a.py", "edits": [{"old": "a", "new": "b"},
                                                                          {"old": "c", "new": "d", "replace_all": True}]})
    assert [(e.old, e.new, e.replace_all) for e in many.edits] == [("a", "b", False), ("c", "d", True)]
    for bad in ({}, {"old": "a", "new": "b", "edits": [{"old": "a", "new": "b"}]}, {"edits": []},
                {"edits": [{"old": "a", "new": "b", "extra": 1}]}, {"old": "a"}):
        with pytest.raises(ValidationError) as caught:
            EditInput.model_validate({"task": "t", "path": "a.py", **bad})
        assert "Workspace request refused" not in caught.value.json(include_context=False, include_url=False), bad


def test_a_bad_edit_in_the_list_names_its_number_and_a_credential_in_it_names_its_line():
    from agentogami.capabilities.tasks.coding_files import EditInput
    with pytest.raises(ValidationError) as caught:
        EditInput.model_validate({"task": "t", "path": "a.py", "edits": [{"old": "a", "new": "b"}, {"old": " ", "new": "x"}]})
    assert "Edit 2" in caught.value.json(include_context=False, include_url=False)
    with pytest.raises(ValidationError) as caught:
        EditInput.model_validate({"task": "t", "path": "a.py", "edits": [
            {"old": "a", "new": "b"}, {"old": "KEY = None", "new": 'x = 1\nKEY = "sk-' + "a1B2c3D4" * 4 + '"'}]})
    shown = caught.value.json(include_context=False, include_url=False)
    assert "line 2 of edit 2's new text looks like a credential value" in shown and "sk-a1B2" not in shown


def test_edits_apply_in_order_each_to_the_result_of_the_one_before():
    edits = [("alpha", "beta", False), ("beta", "gamma", False)]
    assert file_text.apply_edits("alpha one\n", edits) == "gamma one\n"


def test_edits_are_all_or_nothing_and_the_refusal_names_the_failing_edit():
    content = "one\ntwo\nthree\n"
    with pytest.raises(file_text.FileRefused) as caught:
        file_text.apply_edits(content, [("one", "1", False), ("missing", "x", False), ("three", "3", False)])
    reason = caught.value.model_reason
    assert reason.startswith("Edit 2 of 3 failed and nothing was saved. ") and "was not found" in reason
    with pytest.raises(file_text.FileRefused) as caught:
        file_text.apply_edits("a\nb\na\n", [("b", "B", False), ("a", "A", False)])
    assert caught.value.model_reason.startswith("Edit 2 of 3 failed") is False   # two edits: the count is 2
    assert caught.value.model_reason.startswith("Edit 2 of 2 failed and nothing was saved. Found 2 matches")


def test_applying_edits_to_a_big_file_does_not_stop_the_event_loop():
    """A missed edit scores the file's lines for the closest-lines hint (1 s on a 1.2 MB file, pure Python), and
    preparation runs on the event loop. `apply_edits_async` moves it to a thread, so the loop keeps ticking."""
    import asyncio
    import time
    content = "alpha = 1\nbeta = 2\ngamma = 3\n" * 100_000

    async def scenario():
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.001)
                ticks += 1
        task = asyncio.create_task(ticker())
        started = time.monotonic()
        with pytest.raises(file_text.FileRefused) as caught:
            await file_text.apply_edits_async(content, [("delta = 4", "delta = 5", False)])
        elapsed = time.monotonic() - started
        task.cancel()
        return ticks, elapsed, caught.value.model_reason
    ticks, elapsed, reason = asyncio.run(scenario())
    assert "was not found" in reason
    assert elapsed > 0.2, "the miss had real work to do"
    assert ticks >= elapsed * 100, f"{ticks} ticks in {elapsed:.2f} s: the loop was blocked"


def test_one_edit_keeps_the_single_edit_wording():
    with pytest.raises(file_text.FileRefused) as caught:
        file_text.apply_edits("a\n", [("zzz", "y", False)])
    assert not caught.value.model_reason.startswith("Edit ")


@pytest.mark.postgres
def test_a_syntax_error_is_reported_after_a_write_that_still_happens_and_several_edits_apply_at_once(pg_schema):
    from contextlib import ExitStack
    from uuid import uuid4
    from sqlalchemy import select
    from agentogami.contracts import BlobRef
    from agentogami.kernel.state import tables
    from agentogami.testing import tasks
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.fixture_harness import fixture_setup
    from agentogami.testing.lost_response import _checked_contributions
    from agentogami.testing.task_fixture import TaskLostResponseFixture
    from agentogami.testing.tasks import fixture_client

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
                session = "coding-aids-" + uuid4().hex
                created = await tasks.admit(harness, kernel, (("create_task", dict(tasks.CREATE)),), session=session, key=uuid4().hex)
                await tasks.execute(harness, kernel, created)
                task = (await tasks.rows(kernel, harness))["tasks"][0]["task_id"]

                async def operations(run):
                    async with kernel.host.engine.connect() as conn:
                        return (await conn.execute(select(tables.operations).where(
                            tables.operations.c.run_id == run).order_by(tables.operations.c.created_at))).mappings().all()

                bad = "def total(items:\n    return 1\n"
                run = await tasks.admit(harness, kernel, (("ws_write", {"task": task, "path": "tool.py", "content": bad}),),
                                        session=session, key=uuid4().hex)
                await tasks.execute(harness, kernel, run)
                [op] = await operations(run)
                assert op["status"] == "succeeded", "the write still happens"
                assert op["receipt"]["model_result"]["syntax_error"].startswith("SyntaxError: '(' was never closed (line 1, column 10)")
                [row] = (await tasks.rows(kernel, harness))["files"]
                assert await kernel.host.artifacts.open(BlobRef(name=row["blob_name"], sha256=row["sha256"], size=row["size"])) == bad.encode()

                good = "ALPHA = 1\nBETA = 2\nGAMMA = 3\n"
                run = await tasks.admit(harness, kernel, (("ws_write", {"task": task, "path": "ok.py", "content": good}),),
                                        session=session, key=uuid4().hex)
                await tasks.execute(harness, kernel, run)
                [op] = await operations(run)
                assert "syntax_error" not in op["receipt"]["model_result"], "a clean file carries no extra key"

                run = await tasks.admit(harness, kernel, (
                    ("ws_read", {"task": task, "path": "ok.py"}),
                    ("ws_edit", {"task": task, "path": "ok.py", "edits": [{"old": "ALPHA = 1", "new": "ALPHA = 10"},
                                                                          {"old": "GAMMA = 3", "new": "GAMMA = (3"}]})),
                    session=session, key=uuid4().hex)
                await tasks.execute(harness, kernel, run)
                ops = {item["tool"]: item for item in await operations(run)}
                assert ops["ws_edit"]["status"] == "succeeded"
                assert ops["ws_edit"]["receipt"]["model_result"]["syntax_error"].startswith("SyntaxError: '(' was never closed (line 3")
                files = {item["path"]: item for item in (await tasks.rows(kernel, harness))["files"] if not item.get("deleted")}
                stored = [await kernel.host.artifacts.open(BlobRef(name=item["blob_name"], sha256=item["sha256"], size=item["size"]))
                          for item in (await tasks.rows(kernel, harness))["files"] if item["path"] == "ok.py"]
                assert b"ALPHA = 10\nBETA = 2\nGAMMA = (3\n" in stored, "both edits were applied in one call"
                assert set(files) == {"tool.py", "ok.py"}

                # all or nothing: the second edit does not match, so the first is not saved either
                before = len((await tasks.rows(kernel, harness))["files"])
                run = await tasks.admit(harness, kernel, (
                    ("ws_read", {"task": task, "path": "tool.py"}),
                    ("ws_edit", {"task": task, "path": "tool.py", "edits": [{"old": "return 1", "new": "return 2"},
                                                                            {"old": "absent text", "new": "x"}]})),
                    session=session, key=uuid4().hex)
                await tasks.execute(harness, kernel, run)
                ops = {item["tool"]: item for item in await operations(run)}
                assert "ws_edit" not in ops, "a refused preparation admits no operation"
                assert len((await tasks.rows(kernel, harness))["files"]) == before
        with _checked_contributions(composition):
            harness._drive(scenario)
