"""S2 / the code export's compose file, run for real. Render the package of an internal agent with the code
sandbox (`agentogami package --sandbox-image`), keep its `sandbox` service exactly as written (only the image is swapped for
the local build, which has no registry digest), put a minimal client where the app would be, and run it against the shared
socket volume: one command, one skill script, one file in and out, and what Docker says about the sidecar's flags.

Run with Docker access, in tmux on this server. No live model, no published port (the client reaches the socket only), the
project is `hc-s2-<n>`, and everything it made is removed at the end.
"""
import json
import os
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest
import yaml

from test_code_sandbox_doors import SANDBOX_IMAGE, _make_sandboxed
from test_package import _compose, _package, assets, project  # noqa: F401  (fixtures and helpers)

pytestmark = [pytest.mark.docker, pytest.mark.slow]

ROOT = Path(__file__).resolve().parents[2]
CLIENT = r'''
import base64, json, socket, time
def call(op, **args):
    for _ in range(100):
        try:
            s = socket.socket(socket.AF_UNIX); s.connect('/run/agentogami-sandbox/sandbox.sock'); break
        except OSError:
            time.sleep(0.1)
    s.sendall(json.dumps({'v': 1, 'op': op, 'conversation': 'c' * 32, 'args': args}).encode() + b'\n')
    return json.loads(s.makefile().readline())
out = {}
out['echo'] = call('terminal', command='echo from-the-sandbox')
out['skill'] = call('terminal', command='python3 /skills/report/scripts/total.py')
out['put'] = call('put', path='uploads/in.txt', data_b64=base64.b64encode(b'hello').decode())
out['stat'] = call('stat', path='uploads/in.txt')
out['cat'] = call('terminal', command='cat uploads/in.txt; printf made > made.txt; env')
out['get'] = call('get', path='made.txt')
out['skills_ro'] = call('terminal', command='touch /skills/x')
out['net'] = call('terminal', command="python3 -c \"import socket; socket.create_connection(('1.1.1.1', 53), 3)\"")
print('RESULT ' + json.dumps(out))
'''


def docker(*args, check=True, timeout=600, env=None, cwd=None):
    done = subprocess.run(['docker', *args], capture_output=True, text=True, timeout=timeout, env=env, cwd=cwd)
    if check and done.returncode != 0:
        raise AssertionError(f'docker {" ".join(args[:3])} failed: {done.stdout[-800:]} {done.stderr[-800:]}')
    return done.stdout.strip()


@pytest.fixture(scope='module')
def image():
    if subprocess.run(['docker', 'version'], capture_output=True).returncode != 0:
        pytest.skip('Docker is not reachable from this session')
    built = docker('build', '--network', 'none', '-q', '-f', str(ROOT / 'deploy/code-sandbox/Dockerfile'),
                   str(ROOT / 'agentogami/adapters/code_sandbox'),
                   env={**os.environ, 'DOCKER_BUILDKIT': '0'})   # the base is a local image, by digest (S1-API.md)
    built = built.splitlines()[-1].strip()
    assert built.startswith('sha256:'), built
    return built


def test_the_exports_compose_runs_the_sidecar_for_a_client_on_the_shared_socket_volume(image, project, assets, tmp_path,
                                                                                      capsys):
    _make_sandboxed(project)
    (project / 'skills' / 'report' / 'scripts').mkdir(parents=True)
    (project / 'skills' / 'report' / 'SKILL.md').write_text('---\nname: report\ndescription: Totals\n---\nRun scripts/total.py\n')
    (project / 'skills' / 'report' / 'scripts' / 'total.py').write_text('print(sum(range(1, 5)))\n')
    code, out = _package(project, assets, tmp_path, '--sandbox-image', SANDBOX_IMAGE)
    assert code == 0, capsys.readouterr().err
    rendered = _compose(out)
    sidecar = rendered['services']['sandbox']
    assert sidecar['image'] == SANDBOX_IMAGE
    sidecar['image'] = image                     # the local build: it has no registry digest to pin
    assert 'ports' not in sidecar and 'environment' not in sidecar and 'env_file' not in sidecar
    client = {'image': image, 'pull_policy': 'never', 'network_mode': 'none', 'read_only': True, 'user': '65534:65534',
              'cap_drop': ['ALL'], 'entrypoint': ['python3', '-I', '-c', CLIENT],
              'volumes': ['sandbox-socket:/run/agentogami-sandbox'], 'depends_on': {'sandbox': {'condition': 'service_healthy'}}}
    project_name = 'hc-s2-' + uuid4().hex[:8]
    composed = {'name': project_name, 'services': {'sandbox': sidecar, 'client': client}, 'volumes': {'sandbox-socket': {}}}
    (out / 'e2e-compose.yaml').write_text(yaml.safe_dump(composed, sort_keys=False))
    base = ['compose', '-p', project_name, '-f', str(out / 'e2e-compose.yaml')]
    try:
        docker(*base, 'up', '-d', '--wait', '--wait-timeout', '90', 'sandbox', cwd=str(out))
        flags = json.loads(docker('inspect', f'{project_name}-sandbox-1'))[0]
        host = flags['HostConfig']
        assert host['ReadonlyRootfs'] is True and host['NetworkMode'] == 'none' and host['CapDrop'] == ['ALL']
        assert sorted(host['CapAdd']) == ['CAP_CHOWN', 'CAP_KILL', 'CAP_SETGID', 'CAP_SETUID'] or sorted(host['CapAdd']) == [
            'CHOWN', 'KILL', 'SETGID', 'SETUID']
        assert 'no-new-privileges:true' in host['SecurityOpt'] or 'no-new-privileges' in host['SecurityOpt']
        assert host['Sysctls'] == {'kernel.shm_rmid_forced': '1', 'fs.mqueue.queues_max': '0'}
        assert host['PidsLimit'] == 256 and host['Memory'] == 1 << 30 and host['NanoCpus'] == 1_000_000_000
        # the sidecar's environment is the image's own (the Python base's PATH, LANG, version): the door added nothing
        own = json.loads(docker('image', 'inspect', '--format', '{{json .Config.Env}}', image))
        assert sorted(flags['Config']['Env']) == sorted(own), 'the compose file added an environment variable to the sidecar'
        assert not any(word in item for item in flags['Config']['Env'] for word in ('SECRET', 'TOKEN', 'PASSWORD', 'DATABASE', 'AGENTOGAMI'))
        assert flags['State']['Health']['Status'] == 'healthy'
        answer = docker(*base, 'run', '--rm', '-T', 'client', cwd=str(out))
        result = json.loads(answer.rsplit('RESULT ', 1)[1])
        assert result['echo']['result']['stdout'] == 'from-the-sandbox\n' and result['echo']['result']['exit_code'] == 0
        assert result['skill']['result']['stdout'] == '10\n', result['skill']
        assert result['put']['result'] == {'path': 'uploads/in.txt', 'size': 5}
        assert result['stat']['result']['size'] == 5 and result['stat']['result']['downloadable'] is True
        cat = result['cat']['result']['stdout']
        assert cat.startswith('hello') and 'AGENTOGAMI' not in cat and 'SECRET' not in cat and 'KEY' not in cat
        import base64
        assert base64.b64decode(result['get']['result']['data_b64']) == b'made'
        assert result['skills_ro']['result']['exit_code'] != 0 and 'Read-only' in result['skills_ro']['result']['stderr']
        assert result['net']['result']['exit_code'] != 0, 'the sandbox reached the network'
    finally:
        docker(*base, 'down', '-v', '--remove-orphans', check=False, cwd=str(out))
        leftover = docker('ps', '-a', '--filter', f'label=com.docker.compose.project={project_name}', '-q', check=False)
        assert leftover == '', 'the test left a container behind'
