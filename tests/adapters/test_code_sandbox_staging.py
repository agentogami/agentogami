"""S1 / the launcher's `staging_root`, for a brain host that runs inside Docker with the host's socket.

The Docker daemon resolves a bind source on the HOST, so an agent's skills folder (a path inside the app container) must
be copied under a folder that has the same path inside and outside it (Stack 1's SANDBOX_STAGING, like the task sandbox's
`staging_root`). These tests run the launcher with a stand-in for the docker CLI (no Docker needed): what is copied, the
`--mount` the container gets, and the copy's removal on every exit path and by the orphan reaper. The real container
runs a skill script from the copy in tests/hosts/test_skill_sandbox_docker.py.
"""
import asyncio
import os
import stat
from types import SimpleNamespace

import pytest

from agentogami.adapters.code_sandbox import client as wire_client
from agentogami.adapters.code_sandbox import launcher as launcher_module
from agentogami.adapters.code_sandbox.launcher import DockerSidecars, SidecarLimits

IMAGE = 'sha256:' + 'a' * 64
LIMITS = SidecarLimits(cpus=1.0, memory_bytes=256 << 20, max_processes=64, work_bytes=64 << 20)
IDENTITY = SimpleNamespace(run_id='run-staging', root_run_id='root-staging')


@pytest.fixture
def docker_calls(monkeypatch):
    """The docker CLI stands in: every call is recorded, `run` succeeds, `ps` lists nothing."""
    calls = []

    async def fake(*argv, timeout=60):
        calls.append(list(argv))
        return 0, '', ''

    async def ready(*_args, **_kwargs):
        return {}
    monkeypatch.setattr(launcher_module, '_docker', fake)
    monkeypatch.setattr(wire_client, 'request', ready)
    return calls


@pytest.fixture
def skills(tmp_path):
    root = tmp_path / 'skills-of-agent'
    (root / 'refund-1' / 'scripts').mkdir(parents=True)
    (root / 'refund-1' / 'SKILL.md').write_text('refund')
    (root / 'refund-1' / 'SKILL.md').chmod(0o600)
    (root / 'refund-1' / 'scripts' / 'total.py').write_text('print(2)')
    (root / 'refund-1' / 'scripts' / 'total.py').chmod(0o700)
    (root / 'refund-1').chmod(0o700)
    outside = tmp_path / 'secret.txt'
    outside.write_text('host secret')
    (root / 'refund-1' / 'link.txt').symlink_to(outside)
    (root / 'escape').symlink_to(tmp_path)
    return root


@pytest.fixture
def staging(tmp_path):
    folder = tmp_path / 'staging'
    folder.mkdir()
    return folder


def launcher(staging_root, host_id='h-staging'):
    return DockerSidecars(image=IMAGE, limits=LIMITS, host_id=host_id, staging_root=None if staging_root is None else str(staging_root))


def tree(root):
    found = {}
    for here, dirs, names in os.walk(root, followlinks=False):
        for name in dirs + names:
            path = os.path.join(here, name)
            found[os.path.relpath(path, root)] = (stat.S_IFMT(os.lstat(path).st_mode), stat.S_IMODE(os.lstat(path).st_mode))
    return found


def mount_source(calls):
    run = [call for call in calls if call[1:2] == ['run']][-1]   # the latest start
    mount = next(run[i + 1] for i, arg in enumerate(run) if arg == '--mount')
    assert mount.endswith(',dst=/skills,readonly'), mount
    return mount.split('src=', 1)[1].split(',dst=', 1)[0]


def start(sidecars, skills_dir, agent='agent1'):
    return asyncio.run(sidecars.connector(IDENTITY, agent, skills_dir=str(skills_dir)))


def test_the_copy_has_exactly_the_agents_skill_files_with_normalised_modes_and_no_link(docker_calls, skills, staging):
    sidecars = launcher(staging)
    start(sidecars, skills)
    copy = mount_source(docker_calls)
    assert copy.startswith(str(staging) + '/code-sandbox/') and copy.endswith('/skills') and copy != str(skills)
    assert tree(copy) == {
        'refund-1': (stat.S_IFDIR, 0o755),
        'refund-1/SKILL.md': (stat.S_IFREG, 0o644),
        'refund-1/scripts': (stat.S_IFDIR, 0o755),
        'refund-1/scripts/total.py': (stat.S_IFREG, 0o755)}, 'a link, or another entry, was copied'
    assert (skills / 'refund-1' / 'SKILL.md').stat().st_mode & 0o777 == 0o600, 'the source folder was changed'
    for parent in (staging / 'code-sandbox', os.path.dirname(copy)):
        assert os.stat(parent).st_mode & 0o777 == 0o755, 'the daemon must be able to reach the copy'


def test_without_a_staging_root_the_agents_own_folder_is_mounted_unchanged(docker_calls, skills):
    start(launcher(None), skills)
    assert mount_source(docker_calls) == str(skills)


def test_the_copy_is_removed_on_close(docker_calls, skills, staging):
    sidecars = launcher(staging)
    start(sidecars, skills)
    copy = mount_source(docker_calls)
    assert os.path.isdir(copy)
    asyncio.run(sidecars.close())
    assert not os.path.exists(os.path.dirname(copy)), 'close() left the copy'
    assert ['docker', 'rm', '-f'] == docker_calls[-1][:3]
    asyncio.run(sidecars.close())    # idempotent


def test_the_copy_is_removed_when_docker_run_fails(docker_calls, skills, staging, monkeypatch):
    async def refuse(*argv, timeout=60):
        return (125, '', 'no such image') if argv[1] == 'run' else (0, '', '')
    monkeypatch.setattr(launcher_module, '_docker', refuse)
    with pytest.raises(wire_client.SandboxUnavailable):
        start(launcher(staging), skills)
    assert not list((staging / 'code-sandbox').rglob('skills')), 'a failed start left its copy'


def test_the_reaper_removes_a_dead_hosts_copy_and_leaves_another_hosts(docker_calls, skills, staging):
    dead = launcher(staging)
    start(dead, skills)                          # this process "dies" without close()
    left = mount_source(docker_calls)
    other = launcher(staging, host_id='another-host')
    start(other, skills, agent='agent2')
    theirs = mount_source(docker_calls)
    asyncio.run(launcher(staging).reap_orphans())
    assert not os.path.exists(left), "the reaper left the dead host's copy"
    assert os.path.isdir(theirs), "the reaper removed another host's copy"
    asyncio.run(other.close())


def test_a_skills_folder_that_is_not_a_folder_is_refused_not_mounted(docker_calls, tmp_path, staging):
    with pytest.raises(wire_client.SandboxUnavailable):
        start(launcher(staging), tmp_path / 'missing')
    assert not any(call[1:2] == ['run'] for call in docker_calls)
    assert not list((staging / 'code-sandbox').rglob('skills')) if (staging / 'code-sandbox').exists() else True


def test_fresh_keeps_the_staging_root(staging):
    assert launcher(staging).fresh().staging_root == str(staging)
