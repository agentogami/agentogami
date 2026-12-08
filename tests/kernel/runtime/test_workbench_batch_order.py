"""The calls of one model response that touch the workbench run in their given order.

Live builds (gateway responses 52979, 53009 and 53241 of round 3) sent `ws_write` and a read of the same path in ONE response:
the SDK ran them as parallel tasks, so `ws_list` answered "There is no task with that id yet" and `try_agent` "there is no file
... on the workbench" while the write beside them was still in flight. A tool that writes the workbench is an ordered writer
(`_agentogami_ordered_writer`, dispatch/native.py), so a response holding one runs one call at a time, in its order; a response of
reads only stays parallel (tests/kernel/dispatch/test_parallel_call_cap.py).

And a `ws_list` on the conversation's own workbench before its first write is an empty listing (with the client's uploads),
never "no task with that id": the workbench exists for the designer from its first call.
"""
import pytest

from agentogami.hosts.workbench_inputs import NOTE
from test_workbench import OTHER, bench, bench_id, bench_rig, files, task_rows
from test_workbench_inputs import EXPORT, returned, upload


def _rig(runtime_db, monkeypatch, tmp_path):
    rig, _ = bench_rig(runtime_db, monkeypatch, tmp_path)
    rig.allowed_tools |= {'ws_glob'}
    return rig


def _sequential(binding):
    from agentogami.kernel.dispatch.native import sdk_tool
    return sdk_tool(binding).sequential


def test_every_tool_that_writes_the_workbench_runs_its_response_in_order_and_reads_stay_parallel():
    from agentogami.capabilities.exec import runner, scaffold
    from agentogami.capabilities.tasks.coding_files import make_tools
    from brain.trial_tools import try_agent
    workspace = {binding.spec.name: binding for binding in make_tools(None, artifacts=None, idempotency_window_s=600.0)}
    writers = {"ws_write": workspace["ws_write"], "ws_edit": workspace["ws_edit"],
               "run_code": runner.make_code_tool(timeout_s=120.0), "run_in_sandbox": runner.make_tool(timeout_s=120.0),
               "test_scaffold": scaffold.make_tool(timeout_s=120.0), "try_agent": try_agent}
    assert {name: _sequential(binding) for name, binding in writers.items()} == dict.fromkeys(writers, True)
    reads = ("ws_read", "ws_list", "ws_grep", "ws_glob")
    assert {name: _sequential(workspace[name]) for name in reads} == dict.fromkeys(reads, False)


@pytest.mark.postgres
def test_a_read_in_the_same_response_as_a_write_sees_the_write(runtime_db, monkeypatch, tmp_path):
    """The live case: the first write of the conversation (it also makes the workbench) and reads of that path, in one response;
    then an edit and a read of it in one response."""
    rig = _rig(runtime_db, monkeypatch, tmp_path)
    task = bench_id(rig)
    path = 'work/agent/tests/sample-report.md'
    run = bench(rig, [[('ws_write', {'task': task, 'path': path, 'content': 'How many orders came in?\n'}),
                       ('ws_read', {'task': task, 'path': path}),
                       ('ws_list', {'task': task}),
                       ('ws_glob', {'task': task, 'pattern': 'work/agent/tests/*.md'})],
                      [('ws_edit', {'task': task, 'path': path, 'old': 'orders', 'new': 'refunds'}),
                       ('ws_read', {'task': task, 'path': path})]])
    first, second = returned(rig, run, 'ws_read')
    assert isinstance(first, dict) and first['content'] == 'How many orders came in?\n', first
    assert isinstance(second, dict) and second['content'] == 'How many refunds came in?\n', second
    [listed] = returned(rig, run, 'ws_list')
    assert [item['path'] for item in listed['files']] == [path], listed
    [found] = returned(rig, run, 'ws_glob')
    assert isinstance(found, dict) and found['paths'] == [path], found
    assert set(files(rig)) == {path}


@pytest.mark.postgres
def test_ws_list_before_the_first_write_is_an_empty_listing_with_the_uploads_and_makes_nothing(runtime_db, monkeypatch,
                                                                                               tmp_path):
    rig = _rig(runtime_db, monkeypatch, tmp_path)
    task = bench_id(rig)
    upload(rig, tmp_path, 'sales export.csv', EXPORT)
    run = bench(rig, [[('ws_list', {'task': task})], [('ws_list', {})], [('ws_glob', {'task': task, 'pattern': '**/*'})],
                      # the attack: another workspace's workbench id is not this conversation's, made or not
                      [('ws_list', {'task': bench_id(rig, OTHER)})]])
    named, left_out, other = returned(rig, run, 'ws_list')
    inputs = {'note': NOTE, 'files': [{'path': 'work/inputs/sales_export.csv', 'size': len(EXPORT)}], 'not_staged': []}
    assert named == {'files': [], 'inputs': inputs}, named
    assert left_out == {'task': task, 'files': [], 'inputs': inputs}, left_out
    [globbed] = returned(rig, run, 'ws_glob')
    assert globbed == {'paths': [], 'truncated': False}, globbed
    assert 'There is no task with that id yet' in str(other), other
    assert task_rows(rig) == [], 'a read makes no workbench: the host makes it at the first write'
