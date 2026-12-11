"""S1 / the code sandbox server's guarantees, against the real server process on this host (no container).

The host has no container here, so the server runs with `--trust-local-peers` (the test client is in its PID namespace)
and as a child subreaper instead of PID 1. The container-only guarantees (no network, the pids and memory limits, the
unlistable work root, the SO_PEERCRED rule across containers, PID 1 surviving a kill from code) are the Docker probes
in tests/adapters/test_code_sandbox_docker.py.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agentogami.adapters.code_sandbox import server as wire

SERVER = Path(wire.__file__)
A, B = 'a' * 32, 'b' * 32


class Sidecar:
    def __init__(self, tmp_path, *, idle_reap_s=3600.0, max_calls=wire.MAX_CONCURRENT_CALLS):
        self.work = tmp_path / 'work'
        self.work.mkdir()
        self.socket = str(tmp_path / 'sandbox.sock')
        env = {'PATH': os.environ['PATH'], 'AGENTOGAMI_SECRET_OPENAI_API_KEY': 'sk-live-not-for-code',
               'DATABASE_URL': 'postgresql://owner:hunter2@db/prod', 'HOME': str(tmp_path)}
        self.process = subprocess.Popen(
            [sys.executable, '-I', str(SERVER), '--socket', self.socket, '--work', str(self.work),
             '--lib', str(SERVER.parent), '--trust-local-peers', '--idle-reap-s', str(idle_reap_s),
             '--max-calls', str(max_calls)], env=env, start_new_session=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        deadline = time.monotonic() + 10
        while not os.path.exists(self.socket):
            assert self.process.poll() is None, self.process.stderr.read().decode()
            assert time.monotonic() < deadline, 'the server did not start'
            time.sleep(0.02)

    def call(self, op, conversation=A, rpc=None, **args):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.connect(self.socket)
            reader = sock.makefile('rb')
            body = {'v': 1, 'op': op, 'args': args}
            if conversation is not None:
                body['conversation'] = conversation
            sock.sendall(json.dumps(body).encode() + b'\n')
            while True:
                frame = json.loads(reader.readline())
                if 'rpc' in frame:
                    answer = rpc(frame['rpc']['tool'], frame['rpc']['args'])
                    sock.sendall(json.dumps({'rpc_result': {'seq': frame['rpc']['seq'], **answer}}).encode() + b'\n')
                    continue
                return frame

    def ok(self, op, conversation=A, **args):
        frame = self.call(op, conversation, **args)
        assert 'result' in frame, frame
        return frame['result']

    def refused(self, op, conversation=A, **args):
        frame = self.call(op, conversation, **args)
        assert 'error' in frame, frame
        return frame['error']['code']

    def refusal(self, op, conversation=A, **args):
        """The refusal's code and the message the model reads."""
        frame = self.call(op, conversation, **args)
        assert 'error' in frame, frame
        return frame['error']['code'], frame['error']['message']

    def children(self, state=None):
        return [pid for pid, st in wire._children_of(self.process.pid) if state is None or st == state]

    def stop(self):
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.process.wait()


@pytest.fixture
def sidecar(tmp_path):
    started = Sidecar(tmp_path)
    yield started
    started.stop()


def _alive(marker):
    """(pid, command line) of live processes whose command line holds `marker` (a zombie has an empty command line)."""
    found = []
    for name in os.listdir('/proc'):
        if name.isdigit():
            try:
                line = Path(f'/proc/{name}/cmdline').read_bytes()
            except OSError:
                continue
            if marker.encode() in line and int(name) != os.getpid():
                found.append((int(name), line.replace(b'\0', b' ').decode(errors='replace')[:200]))
    return found


def test_terminal_runs_in_the_conversations_folder_and_its_files_stay_between_calls(sidecar):
    first = sidecar.ok('terminal', command='pwd; echo kept > notes.txt')
    assert first['exit_code'] == 0 and first['timed_out'] is False
    folder = first['stdout'].strip()
    assert Path(folder).parent == sidecar.work.resolve() and len(Path(folder).name) == 32
    again = sidecar.ok('terminal', command='cat notes.txt; pwd')
    assert again['stdout'].split() == ['kept', folder]


def test_a_call_sees_none_of_the_servers_environment(sidecar):
    shown = sidecar.ok('terminal', command='env')['stdout']
    assert 'sk-live-not-for-code' not in shown and 'hunter2' not in shown and 'AGENTOGAMI_SECRET' not in shown
    names = {line.split('=', 1)[0] for line in shown.splitlines() if '=' in line}
    assert names <= {'PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR', 'PYTHONDONTWRITEBYTECODE', 'PYTHONUNBUFFERED', 'PWD',
                     'SHLVL', '_'}, names


def test_a_timeout_kills_the_group_and_every_escaped_process_before_the_answer(sidecar):
    marker = 'agentogami-s1-timeout-probe'
    command = (f"sleep 301 & setsid bash -c 'exec -a {marker} sleep 302' & "
               f"(setsid bash -c 'exec -a {marker}-deep sleep 303' &) ; exec -a {marker}-leader sleep 300")
    result = sidecar.ok('terminal', command=command, timeout=1)
    assert result['timed_out'] is True and 'stopped' in result['stderr']
    assert _alive(marker) == [], 'a process of the timed-out call survived its answer'


def test_a_finished_call_leaves_no_background_or_escaped_process(sidecar):
    marker = 'agentogami-s1-finished-probe'
    result = sidecar.ok('terminal', command=f"setsid bash -c 'exec -a {marker} sleep 304' & "
                                             f"nohup bash -c 'exec -a {marker}-bg sleep 305' >/dev/null 2>&1 & sleep 0.5; echo done")
    assert result['stdout'].strip() == 'done' and result['timed_out'] is False
    assert _alive(marker) == [], 'a process of the finished call survived its answer'


def test_the_server_reaps_the_zombies_it_inherits(sidecar):
    # Escapees are reparented to the server (a subreaper here, PID 1 in the container) and killed at the call's end;
    # none may stay a zombie.
    sidecar.ok('terminal', command="for i in 1 2 3 4 5; do (setsid sleep 30 &) ; done; echo spawned")
    deadline = time.monotonic() + 3 * wire.REAP_INTERVAL_S + 2
    while sidecar.children('Z') and time.monotonic() < deadline:
        time.sleep(0.05)
    assert sidecar.children('Z') == [] and sidecar.children() == []


def test_output_over_the_cap_keeps_the_first_40_and_the_last_60_percent(sidecar):
    result = sidecar.ok('terminal', command="python3 -c \"print('H'*30000+'M'*200000+'T'*30000)\"")
    stdout = result['stdout']
    assert result['truncated'] is True
    head, _, tail = stdout.partition('\n\n... [OUTPUT TRUNCATED - ')
    assert head == 'H' * 20_000
    assert tail.endswith('T' * 29_999 + '\n') and len(tail.rsplit('] ...\n\n', 1)[1]) == 30_000
    assert 'bytes omitted out of 260,001 total' in stdout


def test_file_tools_refuse_parent_paths_absolute_paths_and_links_that_lead_out(sidecar, tmp_path):
    outside = tmp_path / 'outside.txt'
    outside.write_text('not yours')
    assert sidecar.refused('write_file', path='../escaped.txt', content='x') == 'outside_folder'
    assert sidecar.refused('read_file', path=str(outside)) == 'outside_folder'
    assert sidecar.refused('read_file', path='/etc/hostname') == 'outside_folder'
    sidecar.ok('terminal', command=f'ln -s {tmp_path} out; ln -s {outside} link.txt')
    assert sidecar.refused('read_file', path='out/outside.txt') == 'outside_folder'
    assert sidecar.refused('read_file', path='link.txt') == 'outside_folder'
    assert sidecar.refused('write_file', path='link.txt', content='overwrite') == 'outside_folder'
    assert sidecar.refused('patch', path='out/outside.txt', old_string='not', new_string='now') == 'outside_folder'
    assert sidecar.refused('search_files', pattern='yours', path='out') == 'outside_folder'
    assert outside.read_text() == 'not yours' and not (sidecar.work.parent / 'escaped.txt').exists()


def test_one_conversation_cannot_reach_anothers_folder(sidecar):
    folder_a = sidecar.ok('terminal', A, command='echo private > secret.txt; pwd')['stdout'].strip()
    assert sidecar.refused('read_file', B, path='secret.txt') == 'not_found'
    assert sidecar.refused('read_file', B, path=f'../{Path(folder_a).name}/secret.txt') == 'outside_folder'
    assert sidecar.refused('read_file', B, path=f'{folder_a}/secret.txt') == 'outside_folder'
    assert sidecar.ok('read_file', A, path='secret.txt')['content'] == '1|private'


def test_read_write_patch_and_search_work_inside_the_folder(sidecar):
    assert sidecar.ok('write_file', path='src/app.py', content='x = 1\ny = 2\n') == {
        'path': 'src/app.py', 'bytes_written': 12}
    assert sidecar.ok('read_file', path='src/app.py') == {'content': '1|x = 1\n2|y = 2', 'total_lines': 2}
    assert sidecar.ok('read_file', path='src/app.py', offset=2, limit=1) == {'content': '2|y = 2', 'total_lines': 2}
    patched = sidecar.ok('patch', path='src/app.py', old_string='y = 2', new_string='y = 3')
    assert patched['replacements'] == 1 and '+y = 3' in patched['diff']
    assert sidecar.refused('patch', path='src/app.py', old_string='absent', new_string='z') == 'no_match'
    sidecar.ok('write_file', path='twice.txt', content='a a')
    assert sidecar.refused('patch', path='twice.txt', old_string='a', new_string='b') == 'ambiguous'
    assert sidecar.ok('search_files', pattern=r'y = \d') == {'matches': ['src/app.py:2:y = 3'], 'total': 1}
    assert sidecar.ok('search_files', pattern='*.py', target='files') == {'files': ['src/app.py'], 'total': 1}
    sidecar.ok('terminal', command="printf 'a\\0b' > blob.bin")
    assert sidecar.refused('read_file', path='blob.bin') == 'binary_file'
    assert sidecar.refused('read_file', path='missing.txt') == 'not_found'


def test_a_patch_that_matches_nothing_or_many_places_says_what_to_send_next(sidecar):
    sidecar.ok('write_file', path='src/app.py', content='x = 1\nx = 1\ny = 2\n')
    code, message = sidecar.refusal('patch', path='src/app.py', old_string='y = 3', new_string='z')
    assert code == 'no_match' and 'src/app.py' in message
    assert 'read_file' in message and 'exactly' in message and 'indentation' in message
    assert 'Do not send this call unchanged' in message
    code, message = sidecar.refusal('patch', path='src/app.py', old_string='x = 1', new_string='x = 2')
    assert code == 'ambiguous' and 'occurs 2 times' in message
    assert 'more surrounding lines' in message and 'replace_all' in message
    assert sidecar.ok('read_file', path='src/app.py')['content'] == '1|x = 1\n2|x = 1\n3|y = 2', 'a refused patch changes nothing'


def test_execute_code_reaches_tools_only_through_the_host_at_most_50_times(sidecar):
    asked = []

    def host(tool, args):
        asked.append((tool, args))
        return {'result': {'echo': args}} if tool == 'web_fetch' else {'error': 'Tool is not available in run_code'}
    code = ("from sandbox_tools import call, ToolError, web_fetch\n"
            "print(web_fetch(url='https://example.test')['echo']['url'])\n"
            "try:\n    call('woo_refund', order=1)\nexcept ToolError as error:\n    print('refused:', error)\n"
            "count = 2\n"
            "while True:\n"
            "    try:\n        call('web_fetch', url='u'); count += 1\n"
            "    except ToolError as error:\n        print('stopped at', count, error); break\n")
    result = sidecar.call('execute_code', rpc=host, code=code)['result']
    assert result['exit_code'] == 0, result
    lines = result['stdout'].splitlines()
    assert lines[0] == 'https://example.test'
    assert lines[1] == 'refused: Tool is not available in run_code'
    assert lines[2].startswith('stopped at 50 the limit of 50 tool calls')
    assert len(asked) == 50 and asked[1] == ('woo_refund', {'order': 1})


def test_calls_past_the_concurrency_cap_are_refused_busy_before_anything_runs(tmp_path):
    sidecar = Sidecar(tmp_path, max_calls=2)
    try:
        running = [threading.Thread(target=sidecar.call, args=('terminal', key), kwargs={'command': 'sleep 2'})
                   for key in (A, B)]
        for thread in running:
            thread.start()
        time.sleep(0.5)
        assert sidecar.refused('terminal', 'c' * 32, command='echo should-not-run > ran.txt') == 'busy'
        for thread in running:
            thread.join()
        assert not list(sidecar.work.glob('*/ran.txt'))
    finally:
        sidecar.stop()


def test_an_idle_folder_is_removed_and_a_new_call_starts_empty(tmp_path):
    sidecar = Sidecar(tmp_path, idle_reap_s=0.5)
    try:
        sidecar.ok('write_file', path='draft.txt', content='old')
        deadline = time.monotonic() + 5
        while list(sidecar.work.iterdir()) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert list(sidecar.work.iterdir()) == []
        assert sidecar.refused('read_file', path='draft.txt') == 'not_found'
    finally:
        sidecar.stop()


def test_forget_removes_the_conversations_folder(sidecar):
    sidecar.ok('write_file', path='draft.txt', content='old')
    assert sidecar.ok('forget') == {'forgotten': True}
    assert list(sidecar.work.iterdir()) == []


def test_requests_without_a_valid_conversation_or_op_are_refused(sidecar):
    assert sidecar.refused('terminal', '../etc', command='true') == 'bad_request'
    assert sidecar.refused('terminal', None, command='true') == 'bad_request'
    assert sidecar.refused('shutdown') == 'bad_request'
    assert sidecar.refused('terminal', command='true', timeout=601) == 'bad_request'


def test_a_client_inside_the_servers_pid_namespace_is_refused():
    # In the container, sandboxed code shares the server's PID namespace: SO_PEERCRED gives its real pid (not 0)
    # and its user is 65534, not the relay's. A same-namespace peer here is that case.
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with left, right:
        assert wire.peer_allowed(left) is False
        assert wire.peer_allowed(left, trust_local_peers=True) is True


def test_a_huge_single_line_file_is_read_with_a_byte_bound_and_the_server_survives(sidecar):
    # Review P5: a 62 MB single line read inside PID 1 took the server past the container's memory. Now the read runs
    # in a child of its own and holds at most READ_LINE_BYTES of a line.
    sidecar.ok('terminal', command="head -c 62000000 /dev/zero | tr '\\0' a > big")
    result = sidecar.ok('read_file', path='big', limit=1)
    assert result['total_lines'] == 1 and len(result['content']) <= wire.READ_MAX_CHARS
    assert 'cut' in result['note']
    assert sidecar.ok('ping', None) == {'ok': True, 'protocol': 1}


def test_the_uid_pool_gives_each_conversation_its_own_uid_and_refuses_by_name_when_full(tmp_path):
    work = tmp_path / 'work'
    work.mkdir()
    server = wire.Server(work_root=str(work), uid_pool=(20000, 2), switch_users=False, idle_reap_s=3600)
    folder_a, uid_a = server.folder(A)
    folder_b, uid_b = server.folder(B)
    server.release(A)
    server.release(B)
    assert {uid_a, uid_b} == {20000, 20001} and folder_a != folder_b
    with pytest.raises(wire.Refused) as full:
        server.folder('c' * 32)
    assert full.value.code == 'sandbox_full'
    assert server.forget(A) == {'forgotten': True}
    assert not Path(folder_a).exists()
    folder_c, uid_c = server.folder('c' * 32)   # the uid came back only after its folder was removed
    assert uid_c == uid_a and folder_c != folder_a


def test_forget_wipes_a_folder_of_any_depth(sidecar):
    # Review round 2, S1: 1,500 nested folders made the recursive wipe fail, and forget still said forgotten.
    sidecar.ok('terminal', command='echo left > keep.txt; python3 -c "import os\nfor i in range(1500):\n'
                                   ' os.mkdir(\'d\'); os.chdir(\'d\')\nopen(\'deep.txt\', \'w\').write(\'x\')"')
    assert sidecar.ok('forget') == {'forgotten': True}
    assert list(sidecar.work.iterdir()) == []


def test_a_uid_whose_cleanup_failed_stays_out_of_the_pool_and_forget_says_so(tmp_path):
    # Review round 2, S1: a failed cleanup handed the uid to the next conversation while the old folder survived.
    work = tmp_path / 'work'
    work.mkdir()
    server = wire.Server(work_root=str(work), uid_pool=(20000, 2), switch_users=False, idle_reap_s=3600)
    folder_a, uid_a = server.folder(A)
    server.release(A)
    _folder_b, uid_b = server.folder(B)
    server.release(B)
    failing = server._remove
    server._remove = lambda name, uid: False
    with pytest.raises(wire.Refused) as refused:
        server.forget(A)
    assert refused.value.code == 'cleanup_failed'
    with pytest.raises(wire.Refused) as full:
        server.folder('c' * 32)   # the pool has only B's uid and A's quarantined one
    assert full.value.code == 'sandbox_full'
    server._remove = failing
    server.reap()                 # the reaper retries the pending cleanup; now it succeeds
    assert not Path(folder_a).exists() and server.pending == {}
    _folder_c, uid_c = server.folder('c' * 32)
    assert uid_c == uid_a != uid_b


def test_forget_waits_for_a_cleanup_the_reaper_already_started(tmp_path):
    # Found by the round-2 Docker run: forget raced the reaper's pass over the same pending folder and said
    # cleanup_failed although the cleanup then succeeded.
    work = tmp_path / 'work'
    work.mkdir()
    server = wire.Server(work_root=str(work), uid_pool=(20000, 1), switch_users=False, idle_reap_s=3600)
    folder, _uid = server.folder(A)
    server.release(A)
    started, slow = threading.Event(), server._remove

    def remove(name, uid):
        started.set()
        time.sleep(0.5)
        return slow(name, uid)
    server._remove = remove
    with server.lock:
        name = server._retire(A)
    reaper = threading.Thread(target=server._cleanup, args=(name,))
    reaper.start()
    started.wait(5)
    # forget's own cleanup of the same folder, while the reaper's is running: it waits, then reports the outcome
    assert server._cleanup(name) is True
    reaper.join()
    assert not Path(folder).exists() and server.pending == {}


def test_a_full_pool_answers_at_once_and_leaves_retries_to_the_reaper(tmp_path):
    # Review round 3 (minor): folder() ran reap() inside the request, ~35 s per stubborn pending cleanup.
    work = tmp_path / 'work'
    work.mkdir()
    server = wire.Server(work_root=str(work), uid_pool=(20000, 1), switch_users=False, idle_reap_s=3600)
    server.folder(A)
    server.release(A)
    with server.lock:
        server._retire(A)            # A's cleanup is pending: its uid is out of the pool
    retried = []
    server._remove = lambda name, uid: retried.append(name) or False
    started = time.monotonic()
    with pytest.raises(wire.Refused) as full:
        server.folder(B)
    assert full.value.code == 'sandbox_full' and time.monotonic() - started < 1 and retried == []
    server.reap()
    assert len(retried) == 1, 'the reaper retries the pending cleanup'


# --- S2 / files in and out (put, get) ----------------------------------------------------------------------

def _b64(data):
    import base64
    return base64.b64encode(data).decode()


def _unb64(text):
    import base64
    return base64.b64decode(text)


def test_a_file_put_into_the_folder_is_the_same_bytes_the_code_reads_and_get_returns_them(sidecar):
    data = bytes(range(256)) * 3 + b'\x00\xff end'     # binary, NULs included: not text, not valid UTF-8
    put = sidecar.ok('put', path='uploads/data.bin', data_b64=_b64(data))
    assert put == {'path': 'uploads/data.bin', 'size': len(data)}
    seen = sidecar.ok('terminal', command='wc -c < uploads/data.bin; sha256sum uploads/data.bin')
    import hashlib
    assert seen['stdout'].split()[0] == str(len(data)) and seen['stdout'].split()[1] == hashlib.sha256(data).hexdigest()
    sidecar.ok('terminal', command="printf 'made by the agent' > report.txt")
    got = sidecar.ok('get', path='report.txt')
    assert _unb64(got['data_b64']) == b'made by the agent' and got['size'] == 17 and got['eof'] is True
    assert got['name'] == 'report.txt' and got['offset'] == 0


def test_a_big_file_moves_in_chunks_with_a_matching_offset_and_a_changed_file_is_noticed(sidecar):
    chunk = wire.TRANSFER_CHUNK_BYTES
    data = (b'0123456789abcdef' * (chunk // 16)) + b'tail'
    up = 'a1' * 16
    first = sidecar.ok('put', path='big.bin', data_b64=_b64(data[:chunk]), upload=up, final=False)
    assert first['size'] == chunk
    assert sidecar.refused('put', path='big.bin', data_b64=_b64(data[chunk:]), offset=chunk - 1, upload=up) == 'bad_offset'
    assert sidecar.refused('get', path='big.bin') == 'not_found', 'nothing is under the final name before the last chunk'
    done = sidecar.ok('put', path='big.bin', data_b64=_b64(data[chunk:]), offset=chunk, upload=up, final=True)
    assert done['size'] == len(data)
    one = sidecar.ok('get', path='big.bin')
    assert one['eof'] is False and len(_unb64(one['data_b64'])) == chunk and one['size'] == len(data)
    two = sidecar.ok('get', path='big.bin', offset=chunk)
    assert two['eof'] is True and _unb64(one['data_b64']) + _unb64(two['data_b64']) == data
    assert one['version'] == two['version'], 'an unchanged file keeps its version across chunks'
    sidecar.ok('terminal', command='echo more >> big.bin')
    assert sidecar.ok('get', path='big.bin', offset=chunk)['version'] != one['version']


def test_the_transfer_bounds_hold_by_name(sidecar):
    over = b'x' * (wire.TRANSFER_CHUNK_BYTES + 1)
    assert sidecar.refused('put', path='a.bin', data_b64=_b64(over)) == 'too_large'
    assert sidecar.refused('put', path='a.bin', data_b64='not base64 !!') == 'bad_request'
    assert sidecar.refused('put', path='a.bin', data_b64=_b64(b'x'), offset=-1) == 'bad_request'
    # a file may not grow past the file bound through chunks
    assert sidecar.refused('put', path='full.bin', data_b64=_b64(b'x'), offset=wire.TRANSFER_MAX_BYTES, upload='b2' * 16) == 'too_large'
    # a file the code made over the bound is not handed out whole
    sidecar.ok('terminal', command=f'head -c {wire.TRANSFER_MAX_BYTES + 1} /dev/zero > huge.bin')
    assert sidecar.refused('get', path='huge.bin') == 'too_large'
    assert sidecar.refused('get', path='missing.bin') == 'not_found'


def test_put_and_get_never_leave_the_conversations_folder_or_follow_a_link(sidecar, tmp_path):
    outside = tmp_path / 'outside.txt'
    outside.write_text('not yours')
    sidecar.ok('terminal', command=f'ln -s {outside} link.txt; mkdir out; ln -s {tmp_path} out/up; mkdir -p sub')
    assert sidecar.refused('put', path='../escaped.bin', data_b64=_b64(b'x')) == 'outside_folder'
    assert sidecar.refused('put', path='/tmp/escaped.bin', data_b64=_b64(b'x')) == 'outside_folder'
    assert sidecar.refused('put', path='link.txt', data_b64=_b64(b'overwritten')) == 'outside_folder'
    assert sidecar.refused('put', path='out/up/escaped.bin', data_b64=_b64(b'x')) == 'outside_folder'
    assert sidecar.refused('get', path='link.txt') == 'outside_folder'
    assert sidecar.refused('get', path=str(outside)) == 'outside_folder'
    assert sidecar.refused('get', path='/etc/hostname') == 'outside_folder'
    assert sidecar.refused('get', path='sub') == 'not_a_file'
    assert sidecar.refused('put', path='sub', data_b64=_b64(b'x')) == 'not_a_file'
    assert outside.read_text() == 'not yours' and not (tmp_path / 'escaped.bin').exists()


def test_one_conversation_cannot_get_or_overwrite_anothers_file(sidecar):
    folder_a = sidecar.ok('terminal', command="pwd; echo secret > private.txt")['stdout'].split()[0]
    sidecar.ok('terminal', B, command='true')
    assert sidecar.refused('get', B, path=f'{folder_a}/private.txt') == 'outside_folder'
    assert sidecar.refused('get', B, path='private.txt') == 'not_found'
    assert sidecar.refused('put', B, path=f'{folder_a}/private.txt', data_b64=_b64(b'x')) == 'outside_folder'
    assert sidecar.ok('terminal', command='cat private.txt')['stdout'] == 'secret\n'


def test_skills_are_not_a_place_to_put_or_get(tmp_path):
    skills = tmp_path / 'skills'
    (skills / 'report').mkdir(parents=True)
    (skills / 'report' / 'SKILL.md').write_text('x')
    work = tmp_path / 'work'
    work.mkdir()
    server = wire.Server(work_root=str(work), skills_root=str(skills), uid_pool=None)
    folder, _uid = server.folder(A)
    for op, args in (('put', {'path': str(skills / 'report' / 'x'), 'data_b64': _b64(b'x')}),
                     ('get', {'path': str(skills / 'report' / 'SKILL.md')})):
        answer = wire.file_op({'op': op, 'args': args, 'folder': folder, 'skills': str(skills.resolve())})
        assert answer['error']['code'] == 'outside_folder', (op, answer)


def test_an_upload_is_atomic_a_stopped_one_leaves_the_old_file_and_two_of_one_name_never_mix(sidecar):
    chunk = wire.TRANSFER_CHUNK_BYTES
    old = b'old contents\n'
    sidecar.ok('put', path='uploads/a.bin', data_b64=_b64(old))
    one, two = 'c1' * 16, 'c2' * 16
    first, second = b'1' * chunk + b'tail-one', b'2' * chunk + b'tail-two'
    # interleaved by hand: both uploads have sent their first chunk when the other finishes
    sidecar.ok('put', path='uploads/a.bin', data_b64=_b64(first[:chunk]), upload=one, final=False)
    sidecar.ok('put', path='uploads/a.bin', data_b64=_b64(second[:chunk]), upload=two, final=False)
    assert _unb64(sidecar.ok('get', path='uploads/a.bin')['data_b64']) == old, 'a half upload is never under the final name'
    sidecar.ok('put', path='uploads/a.bin', data_b64=_b64(first[chunk:]), offset=chunk, upload=one, final=True)
    sidecar.ok('put', path='uploads/a.bin', data_b64=_b64(second[chunk:]), offset=chunk, upload=two, final=True)
    got = sidecar.ok('get', path='uploads/a.bin')
    whole = _unb64(got['data_b64']) + _unb64(sidecar.ok('get', path='uploads/a.bin', offset=chunk)['data_b64'])
    assert whole in (first, second), 'the later upload wins whole; the two never mix'
    assert sidecar.refused('put', path='uploads/a.bin', data_b64=_b64(b'x'), offset=3) == 'bad_request'
    assert sidecar.refused('put', path='uploads/a.bin', data_b64=_b64(b'x'), upload='not-hex') == 'bad_request'
    names = sidecar.ok('terminal', command='ls -A uploads')['stdout'].split()
    assert 'a.bin' in names


def test_an_upload_over_a_folder_or_a_link_at_its_last_chunk_leaves_nothing_behind(sidecar, tmp_path):
    up = 'd1' * 16
    sidecar.ok('terminal', command=f'mkdir -p uploads/dir; ln -s {tmp_path}/x uploads/l')
    for name in ('uploads/dir', 'uploads/l'):
        assert sidecar.refused('put', path=name, data_b64=_b64(b'x'), upload=up) in ('not_a_file', 'outside_folder')
    assert not (tmp_path / 'x').exists()
