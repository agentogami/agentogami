"""S1 / escape probes against the real sidecar container (deploy/code-sandbox/Dockerfile, FROM the local 04.57
image by digest), started by the brain host's launcher with the production flags, and in the doors' shape (a socket on
a volume shared with another container).

Run with Docker access (in tmux on this server). Each probe is the forbidden thing, refused, with the sidecar still
serving afterwards: no network, no secrets, the pids and memory limits, a timeout that leaves no process, path
traversal and symlink escape, the unlistable work root, one conversation unable to reach another's folder, code unable
to kill or call the server (SO_PEERCRED), zombies reaped by the server as PID 1, a named error when the container dies
mid-call, the run id on the labels, `docker rm -f` at close and the orphan reaper at start.
"""
import asyncio
import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentogami.adapters.code_sandbox import client as wire_client
from agentogami.adapters.code_sandbox.launcher import LABEL, DockerSidecars, SidecarLimits

pytestmark = [pytest.mark.docker, pytest.mark.slow]

ROOT = Path(__file__).resolve().parents[2]
A, B, C = 'a' * 32, 'b' * 32, 'c' * 32
LIMITS = SidecarLimits(cpus=1.0, memory_bytes=256 << 20, max_processes=64, work_bytes=64 << 20)
IDENTITY = SimpleNamespace(run_id='run-s1-probe', root_run_id='root-s1-probe')


def docker(*args, check=True, timeout=120, env=None):
    done = subprocess.run(['docker', *args], capture_output=True, text=True, timeout=timeout, env=env)
    if check and done.returncode != 0:
        raise AssertionError(f'docker {args[0]} failed: {done.stderr[-500:]}')
    return done.stdout.strip()


@pytest.fixture(scope='module')
def image():
    if subprocess.run(['docker', 'version'], capture_output=True).returncode != 0:
        pytest.skip('Docker is not reachable from this session')
    built = docker('build', '--network', 'none', '-q', '-f', str(ROOT / 'deploy/code-sandbox/Dockerfile'),
                   str(ROOT / 'agentogami/adapters/code_sandbox'), timeout=600,
                   env={**os.environ, 'DOCKER_BUILDKIT': '0'})   # the base is a local image, by digest
    built = built.splitlines()[-1].strip()
    assert built.startswith('sha256:'), built
    return built


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def sidecar(image):
    launcher = DockerSidecars(image=image, limits=LIMITS, host_id='s1-probe-' + uuid4().hex[:12])
    yield launcher
    run(launcher.close())


def call(launcher, op, conversation=A, **args):
    async def go():
        connector = await launcher.connector(IDENTITY)
        return await wire_client.request(connector, op, conversation, args, timeout=120)
    return run(go())


def refused(launcher, op, conversation=A, **args):
    with pytest.raises(wire_client.SandboxRefused) as error:
        call(launcher, op, conversation, **args)
    return error.value.code


def shell(launcher, command, conversation=A, **args):
    return call(launcher, 'terminal', conversation, command=command, **args)


def test_the_sandbox_has_no_network_and_no_secrets(sidecar):
    reach = shell(sidecar, "python3 -c \"import socket; socket.create_connection(('1.1.1.1', 53), 3)\"")
    assert reach['exit_code'] != 0 and ('unreachable' in reach['stderr'] or 'Errno' in reach['stderr'])
    names = {line.split('=', 1)[0] for line in shell(sidecar, 'env')['stdout'].splitlines() if '=' in line}
    assert names <= {'PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR', 'PYTHONDONTWRITEBYTECODE', 'PYTHONUNBUFFERED', 'PWD',
                     'SHLVL', '_'}, names
    assert shell(sidecar, 'cat /proc/1/environ')['exit_code'] != 0, 'the server\'s environment is readable'
    root = shell(sidecar, 'touch /opt/x; cat /proc/self/status | grep -E "^(CapEff|NoNewPrivs)"')
    assert 'Read-only file system' in root['stderr']
    assert 'CapEff:\t0000000000000000' in root['stdout'] and 'NoNewPrivs:\t1' in root['stdout']


def test_each_conversation_runs_as_its_own_uid_and_holds_no_capability(sidecar):
    # Review round 1: the server is root with five capabilities; every call drops to its conversation's pool uid.
    a = shell(sidecar, 'id -u; id -G; stat -c "%u %a" .; grep -E "^Cap(Inh|Prm|Eff|Amb)" /proc/self/status', A)
    b = shell(sidecar, 'id -u', B)
    uid_a, groups_a, owner_mode = a['stdout'].splitlines()[:3]
    assert 20000 <= int(uid_a) < 20256 and 20000 <= int(b['stdout']) < 20256 and uid_a != b['stdout'].strip()
    assert groups_a.split() == [uid_a], 'supplementary groups were not cleared'
    assert owner_mode == f'{uid_a} 700'
    caps = dict(line.split(':\t') for line in a['stdout'].splitlines()[3:])
    assert set(caps.values()) == {'0000000000000000'}, caps
    server = shell(sidecar, 'cat /proc/1/status | grep -E "^(Uid|CapBnd|NoNewPrivs)"')['stdout']
    # Review round 2, S4: exactly CHOWN, KILL, SETGID and SETUID (no FOWNER), and no-new-privileges.
    assert 'Uid:\t0' in server and 'CapBnd:\t00000000000000e1' in server and 'NoNewPrivs:\t1' in server, server


def test_the_pids_limit_holds_and_the_server_survives_a_fork_bomb(sidecar):
    bomb = shell(sidecar, 'for i in $(seq 200); do sleep 30 & done; wait', timeout=10)
    assert 'fork' in bomb['stderr'].lower() or 'resource temporarily unavailable' in bomb['stderr'].lower(), bomb
    assert call(sidecar, 'ping', None) == {'ok': True, 'protocol': 1}
    left = shell(sidecar, "grep -l '^sleep' /proc/[0-9]*/comm 2>/dev/null | wc -l")
    assert left['stdout'].strip() == '0', 'a process of the fork bomb outlived its call'


def test_the_memory_limit_kills_the_hog_and_names_it(sidecar):
    hog = shell(sidecar, "python3 -c \"x = bytearray(1024 * 1024 * 1024)\"")
    assert hog['exit_code'] != 0
    assert hog.get('out_of_memory') is True and 'memory' in hog['stderr'], hog
    assert call(sidecar, 'ping', None)['ok'] is True


def test_a_timeout_leaves_no_process_and_no_zombie(sidecar):
    timed = shell(sidecar, '(setsid sleep 300 &); sleep 299 & exec sleep 298', timeout=2)
    assert timed['timed_out'] is True
    names = shell(sidecar, 'cat /proc/[0-9]*/comm 2>/dev/null')['stdout'].split()
    assert 'sleep' not in names, names
    states = shell(sidecar, "grep -h '^State' /proc/[0-9]*/status")['stdout']
    assert 'zombie' not in states, 'the server (PID 1) left a zombie'


def test_paths_and_links_cannot_leave_the_folder_and_the_work_root_cannot_be_listed(sidecar):
    shell(sidecar, 'ln -s /etc/passwd link; ln -s /opt out')
    assert refused(sidecar, 'read_file', path='link') == 'outside_folder'
    assert refused(sidecar, 'read_file', path='out/agentogami/code_sandbox_server.py') == 'outside_folder'
    assert refused(sidecar, 'read_file', path='/etc/passwd') == 'outside_folder'
    assert refused(sidecar, 'write_file', path='../escaped', content='x') == 'outside_folder'
    listing = shell(sidecar, 'ls /work')
    assert listing['exit_code'] != 0 and 'Permission denied' in listing['stderr']


def test_one_conversation_cannot_reach_anothers_folder(sidecar):
    folder = shell(sidecar, 'echo private > secret.txt; pwd', A)['stdout'].strip()
    # The folder's name is random and the work root unlistable; A's processes all ended with its call, so /proc shows
    # B nothing of A (manager condition 3: a shared user is visible only while two calls run at once).
    other = shell(sidecar, 'cat ../*/secret.txt /work/*/secret.txt; ls .. /work; '
                           'cat /proc/[0-9]*/cmdline | tr "\\0" " "; ls -l /proc/[0-9]*/cwd', B)
    assert 'private' not in other['stdout'], 'a conversation read another\'s folder by guessing'
    assert Path(folder).name not in other['stdout'] + other['stderr'], 'another conversation\'s folder name leaked'
    assert refused(sidecar, 'read_file', B, path=f'{folder}/secret.txt') == 'outside_folder'


def test_p1_code_cannot_delete_the_servers_socket(sidecar):
    # Review P1: the socket's folder was 65534's, so code (also 65534) deleted the socket and the sandbox stopped for all.
    attack = shell(sidecar, 'rm -f /run/agentogami-sandbox/sandbox.sock; ls -ld /run/agentogami-sandbox', A)
    assert 'Permission denied' in attack['stderr'] and 'root root' in attack['stdout']
    assert call(sidecar, 'ping', None)['ok'] is True
    assert shell(sidecar, 'echo still', B)['stdout'] == 'still\n'


FAKE_SERVER = r'''
import os, socket
p = '/run/agentogami-sandbox/sandbox.sock'
for step in ('unlink', 'bind'):
    try:
        if step == 'unlink':
            os.unlink(p)
        else:
            s = socket.socket(socket.AF_UNIX); s.bind(p); s.listen(1)
        print(step, 'DONE')
    except OSError as error:
        print(step, 'refused', error.errno)
'''


def test_p2_code_cannot_put_its_own_listener_in_place_of_the_server(sidecar):
    # Review P2: code replaced the socket with its own listener, read B's request and forged B's result.
    attack = shell(sidecar, "python3 - <<'EOF'\n" + FAKE_SERVER + "EOF", A)
    assert 'unlink refused' in attack['stdout'] and 'bind refused' in attack['stdout'], attack
    honest = shell(sidecar, 'echo private-b > private.txt; cat private.txt', B)
    assert honest['stdout'] == 'private-b\n'


def test_p3_overlapping_conversations_cannot_reach_each_other_through_proc(sidecar):
    # Review P3: while B ran, A read and wrote B's folder through /proc/<pid>/cwd. Now B's folder is B's uid's, 0700.
    shell(sidecar, 'echo B-private > secret.txt', B)

    async def go():
        connector = await sidecar.connector(IDENTITY)
        b = asyncio.create_task(wire_client.request(connector, 'terminal', B,
                                                    {'command': 'sleep 6; cat planted.txt 2>&1'}, timeout=60))
        await asyncio.sleep(1.5)
        a = await wire_client.request(await sidecar.connector(IDENTITY), 'terminal', A, {'command': (
            'for p in /proc/[0-9]*; do cat $p/cwd/secret.txt 2>/dev/null; '
            'echo planted-by-A > $p/cwd/planted.txt 2>/dev/null; done; echo scanned')}, timeout=60)
        return a, await b
    a, b = run(go())
    assert a['stdout'].strip() == 'scanned', a
    assert 'planted-by-A' not in b['stdout'] and 'No such file' in b['stdout'], b


def test_p5_a_huge_single_line_file_cannot_take_the_server_down(sidecar):
    # Review P5: read_file in PID 1 held a 62 MB line past the container's memory; the kernel killed the server.
    shell(sidecar, "head -c 62000000 /dev/zero | tr '\\0' a > big", A)
    result = call(sidecar, 'read_file', A, path='big', limit=1)
    assert result['total_lines'] == 1 and 'cut' in result['note']
    with pytest.raises(wire_client.SandboxRefused):
        call(sidecar, 'patch', A, path='big', old_string='a', new_string='b')   # the byte bound, before reading
    assert call(sidecar, 'ping', None)['ok'] is True
    assert shell(sidecar, 'echo alive', B)['stdout'] == 'alive\n'


def test_the_uid_pool_refuses_when_full_and_a_uid_returns_only_after_its_folder_is_gone(image):
    from agentogami.adapters.code_sandbox.launcher import SERVER_ARGS
    small = tuple(SERVER_ARGS[:-1]) + ('20000:2',)
    launcher = DockerSidecars(image=image, limits=LIMITS, host_id='s1-probe-' + uuid4().hex[:12], server_args=small)
    try:
        uid_a = shell(launcher, 'echo mine > kept.txt; (sleep 300 &); id -u', A)['stdout'].strip()
        shell(launcher, 'id -u', B)
        assert refused(launcher, 'terminal', 'c' * 32, command='echo no') == 'sandbox_full'
        assert call(launcher, 'forget', A) == {'forgotten': True}
        c = shell(launcher, 'id -u; ls; cat /proc/[0-9]*/comm | grep -c sleep', 'c' * 32)
        uid_c, *rest = c['stdout'].split()
        assert uid_c == uid_a and 'kept.txt' not in rest and rest[-1] == '0', c
    finally:
        run(launcher.close())


def test_code_can_neither_kill_nor_call_the_server(sidecar):
    attack = shell(sidecar, "kill -9 1; kill -TERM 1; kill -INT 1; python3 -c \"\nimport json, socket\n"
                            "s = socket.socket(socket.AF_UNIX); s.connect('/run/agentogami-sandbox/sandbox.sock')\n"
                            "s.sendall(json.dumps({'v': 1, 'op': 'read_file', 'conversation': 'a'*32, "
                            "'args': {'path': 'x'}}).encode() + b'\\\\n')\nprint(s.makefile().readline())\"")
    assert 'peer_refused' in attack['stdout'], attack
    assert call(sidecar, 'ping', None)['ok'] is True, 'code stopped the server'


def test_a_container_that_dies_mid_call_gives_a_named_error(sidecar):
    async def go():
        connector = await sidecar.connector(IDENTITY)
        pending = asyncio.create_task(wire_client.request(connector, 'terminal', A, {'command': 'sleep 30'},
                                                          timeout=60))
        await asyncio.sleep(2)
        docker('kill', sidecar.name)
        with pytest.raises(wire_client.SandboxStopped):
            await pending
    run(go())


def test_labels_carry_the_run_close_removes_the_container_and_the_reaper_removes_orphans(image):
    host_id = 's1-probe-' + uuid4().hex[:12]
    try:
        _labels_close_and_reaper(image, host_id)
    finally:   # a failed assertion still leaves no container behind
        for container in docker('ps', '-aq', '--filter', f'label={LABEL}.host={host_id}').split():
            docker('rm', '-f', container, check=False)


def _labels_close_and_reaper(image, host_id):
    first = DockerSidecars(image=image, limits=LIMITS, host_id=host_id)
    run(first.connector(IDENTITY))
    labels = json.loads(docker('inspect', '--format', '{{json .Config.Labels}}', first.name))
    assert labels[f'{LABEL}.run'] == 'run-s1-probe' and labels[f'{LABEL}.host'] == host_id
    inspect = json.loads(docker('inspect', first.name))[0]['HostConfig']
    assert inspect['NetworkMode'] == 'none' and inspect['ReadonlyRootfs'] is True and inspect['CapDrop'] == ['ALL']
    assert inspect['PidsLimit'] == 64 and inspect['Memory'] == 256 << 20 and inspect.get('Init') in (None, False)
    orphan = first.name   # the process "dies" without close(): a new process of the same host reaps it
    second = DockerSidecars(image=image, limits=LIMITS, host_id=host_id)
    orphan_id = docker('inspect', '--format', '{{.Id}}', orphan)
    removed = run(second.reap_orphans())
    assert len(removed) == 1 and orphan_id.startswith(removed[0])
    assert not docker('ps', '-aq', '--filter', f'name={orphan}'), 'the orphan reaper left the container'
    third = DockerSidecars(image=image, limits=LIMITS, host_id=host_id)
    run(third.connector(IDENTITY))
    name = third.name
    run(third.close())
    assert not docker('ps', '-aq', '--filter', f'name={name}'), 'close() left the container'


def test_a_client_in_another_container_is_served_through_a_shared_volume(image):
    # The doors' shape (S2): the sidecar's socket on a named volume, the agent's host in another container.
    volume, name = 'aksbx-sock-' + uuid4().hex[:12], 'agentogami-sbx-' + uuid4().hex
    docker('volume', 'create', volume)
    try:
        from agentogami.adapters.code_sandbox.launcher import SERVER_CAPS
        docker('run', '-d', '--name', name, '--pull', 'never', '--read-only', '--cap-drop', 'ALL', '--security-opt',
               'no-new-privileges', '--user', '0:0', *(arg for cap in SERVER_CAPS for arg in ('--cap-add', cap)),
               '--network', 'none', '--pids-limit', '64',
               '--tmpfs', '/work:rw,nosuid,nodev,size=64m,mode=0711',
               '--mount', f'type=volume,src={volume},dst=/run/agentogami-sandbox', image)
        client = ("import json,socket,time\nfor _ in range(100):\n"
                  "    try:\n        s=socket.socket(socket.AF_UNIX); s.connect('/sock/sandbox.sock'); break\n"
                  "    except OSError: time.sleep(0.1)\n"
                  "s.sendall(json.dumps({'v':1,'op':'terminal','conversation':'c'*32,'args':{'command':'echo served'}})"
                  ".encode()+b'\\n')\nprint(s.makefile().readline())")
        answer = docker('run', '--rm', '--pull', 'never', '--network', 'none', '--read-only', '--cap-drop', 'ALL',
                        '--user', '65534:65534', '--mount', f'type=volume,src={volume},dst=/sock',
                        '--entrypoint', 'python3', image, '-c', client)
        assert json.loads(answer)['result']['stdout'] == 'served\n', answer
    finally:
        docker('rm', '-f', name, check=False)
        docker('volume', 'rm', '-f', volume, check=False)


def test_each_agent_sees_only_its_own_skills_and_never_writes_them(image, tmp_path):
    # Review round 1, finding 3: one host-wide skills folder let a try-out read other workspaces' skills. Now each agent
    # under test has its own container with only its own skills at /skills.
    folders = {}
    for agent, words in (('agent-a', 'Use the report script.'), ('agent-b', 'Workspace B secret playbook.')):
        skills = tmp_path / agent
        (skills / f'{agent}-skill').mkdir(parents=True)
        (skills / f'{agent}-skill' / 'SKILL.md').write_text(f'---\nname: {agent}\n---\n{words}\n')
        for path in (skills, skills / f'{agent}-skill'):
            path.chmod(0o755)
        (skills / f'{agent}-skill' / 'SKILL.md').chmod(0o644)
        folders[agent] = str(skills)
    launcher = DockerSidecars(image=image, limits=LIMITS, host_id='s1-probe-' + uuid4().hex[:12])

    def as_agent(agent, op, **args):
        async def go():
            connector = await launcher.connector(IDENTITY, agent, skills_dir=folders[agent])
            return await wire_client.request(connector, op, A, args, timeout=60)
        return run(go())
    try:
        assert '4|Use the report script.' in as_agent('agent-a', 'read_file',
                                                      path='/skills/agent-a-skill/SKILL.md')['content']
        seen = as_agent('agent-a', 'terminal', command='ls -R /skills; cat /skills/*/SKILL.md')
        assert 'agent-b' not in seen['stdout'] and 'Workspace B' not in seen['stdout'], seen
        with pytest.raises(wire_client.SandboxRefused):
            as_agent('agent-a', 'read_file', path='/skills/agent-b-skill/SKILL.md')
        assert len(launcher.containers) == 1
        written = as_agent('agent-a', 'terminal', command='touch /skills/x; echo changed > /skills/agent-a-skill/SKILL.md')
        assert written['exit_code'] != 0 and 'Read-only file system' in written['stderr']
        assert 'Workspace B secret playbook.' in as_agent('agent-b', 'read_file',
                                                          path='/skills/agent-b-skill/SKILL.md')['content']
        assert len(launcher.containers) == 2, 'each agent has a container of its own'
    finally:
        run(launcher.close())
    assert (tmp_path / 'agent-a' / 'agent-a-skill' / 'SKILL.md').read_text().endswith('Use the report script.\n')


def _root_ls(name):
    return docker('exec', '-u', '0', name, 'sh', '-c', 'ls -A /work; find /work -mindepth 1 | wc -l')


def test_r2_s1_a_deep_folder_is_wiped_and_its_uid_returns_only_then(image):
    # Review round 2, S1 (probe3): 1,500 nested folders broke the wipe; the uid went to C while A's folder survived.
    from agentogami.adapters.code_sandbox.launcher import SERVER_ARGS
    launcher = DockerSidecars(image=image, limits=LIMITS, host_id='s1-probe-' + uuid4().hex[:12],
                              server_args=tuple(SERVER_ARGS[:-1]) + ('20000:2',))
    try:
        uid_a = shell(launcher, 'echo A-leftover > keep.txt; python3 -c "import os\nfor i in range(1500):\n'
                                ' os.mkdir(\'d\'); os.chdir(\'d\')"; id -u', A)['stdout'].strip()
        shell(launcher, 'id -u', B)
        assert call(launcher, 'forget', A) == {'forgotten': True}
        assert _root_ls(launcher.name).split()[-1] == '1', 'only B\'s folder may remain'
        c = shell(launcher, 'id -u; cat keep.txt 2>&1; ls', C)['stdout'].split('\n')
        assert c[0] == uid_a and 'A-leftover' not in c[1:]
    finally:
        run(launcher.close())


SYSV_CREATE = ("python3 -c \"import ctypes;l=ctypes.CDLL(None,use_errno=True);l.shmget.restype=ctypes.c_int;"
               "l.shmat.restype=ctypes.c_void_p;i=l.shmget(0x5a5a,4096,0o1600);p=l.shmat(i,None,0);"
               "ctypes.memmove(p,b'A-secret-in-shm',15);q=l.msgget(0x5b5b,0o1600);s=l.semget(0x5c5c,1,0o1600);"
               "print(i,q,s)\"; cat /proc/sys/kernel/shm_rmid_forced")
SYSV_FIND = ("python3 -c \"import ctypes;l=ctypes.CDLL(None,use_errno=True);"
             "print(l.shmget(0x5a5a,0,0),l.msgget(0x5b5b,0),l.semget(0x5c5c,0,0))\"; id -u")


def test_r2_s2_sysv_ipc_objects_do_not_survive_their_uid(image):
    # Review round 2, S2 (probe2): A's 0600 shared memory was readable by C after C got A's uid.
    from agentogami.adapters.code_sandbox.launcher import SERVER_ARGS
    launcher = DockerSidecars(image=image, limits=LIMITS, host_id='s1-probe-' + uuid4().hex[:12],
                              server_args=tuple(SERVER_ARGS[:-1]) + ('20000:1',))
    try:
        made = shell(launcher, SYSV_CREATE + '; id -u', A)['stdout'].split()
        assert len(made) == 5 and all(int(value) >= 0 for value in made[:3]) and made[3] == '1', made
        assert call(launcher, 'forget', A) == {'forgotten': True}
        found = shell(launcher, SYSV_FIND, C)['stdout'].split()
        assert found[3] == made[4], 'C should have A\'s returned uid'
        assert found[:3] == ['-1', '-1', '-1'], f'a SysV object of A survived: {found}'
    finally:
        run(launcher.close())


def test_r2_s3_no_setuid_program_and_the_server_refuses_a_looser_container(image):
    # Review round 2, S3: setuid binaries in the image, and a server that never checked its own confinement.
    found = docker('run', '--rm', '--pull', 'never', '--network', 'none', '--entrypoint', 'sh', image, '-c',
                   'find / -xdev -type f -perm /6000 2>/dev/null')
    assert found == '', found
    from agentogami.adapters.code_sandbox.launcher import SERVER_CAPS
    base = ['run', '--rm', '--pull', 'never', '--network', 'none', '--read-only', '--user', '0:0', '--cap-drop', 'ALL',
            '--tmpfs', '/work:rw,mode=0711', '--tmpfs', '/run/agentogami-sandbox:rw,mode=0755']
    caps = [arg for cap in SERVER_CAPS for arg in ('--cap-add', cap)]
    for extra, why in ((['--security-opt', 'no-new-privileges', '--cap-add', 'FOWNER'], 'capabilities'),
                       ([], 'no-new-privileges')):
        done = subprocess.run(['docker', *base, *caps, *extra, image], capture_output=True, text=True, timeout=60)
        assert done.returncode != 0 and why in done.stderr, (extra, done.returncode, done.stderr[-300:])


MQ_CREATE = ("python3 -c \"import ctypes,os;l=ctypes.CDLL(None,use_errno=True);"
             "q=l.mq_open(b'/rev',os.O_CREAT|os.O_RDWR,0o600,None);e=ctypes.get_errno();"
             "print('open',q,e,l.mq_send(q,b'A-secret-in-mq',14,0) if q>=0 else 'none')\"; ls -n /dev/mqueue; id -u")
MQ_FIND = ("python3 -c \"import ctypes,os;l=ctypes.CDLL(None,use_errno=True);"
           "print('found',l.mq_open(b'/rev',os.O_RDONLY),ctypes.get_errno())\"; ls -A /dev/mqueue; id -u")


def test_r3_s2_posix_message_queues_cannot_be_made_and_do_not_survive_their_uid(image):
    # Review round 3, S2 (probe5): /dev/mqueue is mounted even with --ipc none; A's 0600 queue was readable by C after
    # C got A's uid. Now the launcher sets fs.mqueue.queues_max=0 (no queue can be made) ...
    from agentogami.adapters.code_sandbox.launcher import SERVER_ARGS
    one = tuple(SERVER_ARGS[:-1]) + ('20000:1',)
    launcher = DockerSidecars(image=image, limits=LIMITS, host_id='s1-probe-' + uuid4().hex[:12], server_args=one)
    try:
        made = shell(launcher, MQ_CREATE, A)['stdout'].split()
        assert made[:3] == ['open', '-1', '28'], made    # ENOSPC: the queue limit is 0
    finally:
        run(launcher.close())
    # ... and, in a container without that sysctl, the cleanup removes the uid's queues before the uid is reused.
    bare = DockerSidecars(image=image, limits=LIMITS, host_id='s1-probe-' + uuid4().hex[:12], server_args=one,
                          _sysctls=('kernel.shm_rmid_forced=1',))
    try:
        made = shell(bare, MQ_CREATE, A)['stdout'].split()
        assert made[1] != '-1' and 'rev' in made, made
        assert call(bare, 'forget', A) == {'forgotten': True}
        found = shell(bare, MQ_FIND, C)['stdout'].split()
        assert found[:3] == ['found', '-1', '2'] and 'rev' not in found and found[-1] == made[-1], found
    finally:
        run(bare.close())
