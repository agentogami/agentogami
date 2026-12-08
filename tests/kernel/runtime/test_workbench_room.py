"""A workbench run stages what fits in the sandbox's room for files; the platform's try transcripts never block a run.

Live run par-s2-p14-0202 (uc22, Stack 2, 2026-11-26): three try_agent transcripts under work/tries/ (18,676 + 16,741 +
39,446 bytes) took the workbench past the operator's 65,536-byte manifest ceiling, and from then on every run_code (even
`print(1)`) and test_scaffold was refused before start, while the folder cap (256 MiB) still accepted every write. The model
cannot write or remove a transcript (work/tries/ is the host's), so nothing it could do would have fixed it.

Now the designer's own files are staged whole (the sandbox refuses by name when they alone do not fit), the client's uploads
fit in the room left (unchanged), and the try transcripts after them, newest first; a transcript that does not fit is
listed in work/tries/_not_staged.txt with its size, and ws_read still reads it.

The sandbox is the real local image, as tests/kernel/runtime/test_workbench.py runs it (`docker` mark).
"""
import pytest

from test_task_mutations import capability_rows
from test_tasks import tool_returns
from test_workbench import bench, bench_id, bench_rig, operations, stdout


def _as_try(rig, written, number):
    """Move the workbench file `written` to work/tries/<number>.json, as if try_agent had written it (the host's own writer,
    hosts/try_files.py, is the only one that may write there; a full try_agent journey is not needed for what is staged)."""
    from sqlalchemy import update
    from agentogami.hosts.task_schema import task_tables
    tables = task_tables()
    path = f'work/tries/{number}.json'
    [state] = capability_rows(rig, 'workspaces')
    manifest = dict(state['manifest'])
    file_id = manifest.pop(written)
    manifest[path] = file_id
    files, workspaces = tables['files'].table, tables['workspaces'].table
    rig.db.execute(update(files).where(files.c.client_id == rig.client_id, files.c.file_id == file_id).values(path=path))
    rig.db.execute(update(workspaces).where(workspaces.c.client_id == rig.client_id,
                                            workspaces.c.task_id == state['task_id']).values(manifest=manifest))


LIST = ("import os\n"
        "print('TRIES', sorted(os.listdir('work/tries')))\n"
        "print(open('work/tries/_not_staged.txt').read())\n"
        "print('TOOL', open('work/tool.py').read())\n")


@pytest.mark.postgres
@pytest.mark.docker
def test_try_transcripts_past_the_room_never_block_a_run_newest_staged_first(runtime_db, monkeypatch, tmp_path):
    rig, _ = bench_rig(runtime_db, monkeypatch, tmp_path)
    task = bench_id(rig)
    sizes = {1: 25_000, 2: 20_000, 3: 30_000}   # 75,000 bytes of transcripts: more than the rig's 65,536-byte room
    bench(rig, [[('ws_write', {'task': task, 'path': 'work/tool.py', 'content': 'print("tool")\n'})],
                *([('ws_write', {'task': task, 'path': f'work/t{n}.json', 'content': 'x' * size})] for n, size in sizes.items())])
    for number in sizes:
        _as_try(rig, f'work/t{number}.json', number)
    run = bench(rig, [[('run_code', {'task': task, 'code': 'print(1)'})],
                      [('run_code', {'task': task, 'code': LIST})],
                      [('ws_read', {'task': task, 'path': 'work/tries/1.json', 'limit': 1})]])
    said = '\n'.join(map(str, tool_returns(rig, run)))
    assert 'could not start' not in said and 'again shortly' not in said, said
    assert [row['status'] for row in operations(runtime_db, run) if row['tool'] == 'run_code'] == ['succeeded'] * 2, said
    first, listed = stdout(runtime_db, run)
    assert first.strip() == '1'
    # newest first: 3 and 2 fit (50,000 bytes and their paths), 1 does not, and the listing names it with its size
    assert "TRIES ['2.json', '3.json', '_not_staged.txt']" in listed, listed
    assert '1.json  25,000 bytes' in listed and 'ws_read' in listed, listed
    assert 'TOOL print("tool")' in listed, "the designer's own files are always staged"
    assert "'path': 'work/tries/1.json'" in said and "'content': 'xxxx" in said, 'ws_read still reads a transcript not staged'


@pytest.mark.postgres
@pytest.mark.docker
def test_designer_files_past_the_room_are_refused_by_name_and_the_run_is_no_effect(runtime_db, monkeypatch, tmp_path):
    """The designer's own files are staged whole or not at all: the sandbox refuses by name (the limit, the largest file) and
    the model can act on it (overwrite the file with a smaller one); it is never told to try again shortly."""
    rig, _ = bench_rig(runtime_db, monkeypatch, tmp_path)
    task = bench_id(rig)
    run = bench(rig, [[('ws_write', {'task': task, 'path': 'work/big.csv', 'content': 'y' * 70_000})],
                      [('run_code', {'task': task, 'code': 'print(1)'})]])
    [operation] = [row for row in operations(runtime_db, run) if row['tool'] == 'run_code']
    assert operation['status'] == 'failed', operation['status']
    said = operation['receipt']['model_result']
    assert 'work/big.csv (70,000 bytes)' in said and '65,536 bytes' in said, said
    assert 'again shortly' not in said and 'could not start' not in said, said
