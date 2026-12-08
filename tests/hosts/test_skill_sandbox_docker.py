"""Item K review round 1 (S3-3): a designed skill's script runs from its read-only mount in the code sandbox of the brain host.

The brain host's `CodeSandboxHost` gets `skills_for` from the workspace roots (`wiring.open_kernel`): the agent's own sidecar
mounts only that agent's skills that have scripts, at /skills/<folder>/ (the path `invoke_skill` gives the model). The probe
runs the script with `terminal` through the real sidecar image, and a second agent's sandbox does not see it. Run with
Docker access (in tmux on this server). The doors' compose mounts are S2's.
"""
import asyncio
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentogami.adapters.code_sandbox import client as wire_client
from agentogami.adapters.code_sandbox.launcher import DockerSidecars
from agentogami.capabilities.skills import scan_skill
from agentogami.hosts import brain_designer_ops as engine
from agentogami.hosts.code_sandbox import CodeSandboxHost, agent_key
from agentogami.hosts.skill_roots import WorkspaceSkillRoots
from tests.adapters.test_code_sandbox_docker import LIMITS, image  # noqa: F401
from tests.hosts.test_designer_skill_roots import FILES_A, keep, spec_for, workspace

pytestmark = [pytest.mark.docker, pytest.mark.slow]
CONVERSATION = 'c' * 32
IDENTITY = SimpleNamespace(run_id='run-k-probe', root_run_id='root-k-probe')


def test_a_skill_script_runs_from_its_mount_and_only_for_the_agent_that_has_it(image, tmp_path):  # noqa: F811
    products, store, wid = workspace(tmp_path)
    _, other_store, other_wid = workspace(tmp_path, name='more', who='u2')
    package = scan_skill('refund-playbook', FILES_A)
    keep(store, wid, package)
    mine = spec_for(wid, [package], scripts=True)
    plain = spec_for(other_wid, [], scripts=True)      # another workspace's agent, with no skills at all
    folder = os.path.basename(engine.skill_folder('refund-playbook', package['pin']))
    roots = WorkspaceSkillRoots(products)
    host = CodeSandboxHost(launcher=DockerSidecars(image=image, limits=LIMITS, host_id='k-probe-' + uuid4().hex[:12]),
                           ).with_skills(roots.mount_for)

    async def ask(spec, command):
        key = agent_key(spec)
        host.register(key, spec)
        connector = await host.connector_for(IDENTITY, key)
        return await wire_client.request(connector, 'terminal', CONVERSATION, {'command': command}, timeout=120)

    async def scenario():
        ran = await ask(mine, f'python3 /skills/{folder}/scripts/total.py')
        assert ran['exit_code'] == 0 and ran['stdout'].strip() == '2', ran
        read = await ask(mine, f'cat /skills/{folder}/SKILL.md')
        assert 'refund-playbook' in read['stdout']
        written = await ask(mine, f'echo x > /skills/{folder}/scripts/total.py; touch /skills/new')
        assert written['exit_code'] != 0 and 'Read-only file system' in written['stderr'], written
        seen = await ask(plain, 'ls -A /skills; echo done')
        assert folder not in seen['stdout'] and seen['stdout'].strip().endswith('done'), seen
        assert len(host._launcher.containers) == 2, 'each agent has a container of its own'
    try:
        asyncio.run(scenario())
    finally:
        asyncio.run(host.aclose())


def test_with_a_staging_root_the_script_runs_from_the_staged_copy_which_goes_with_the_container(image, tmp_path):  # noqa: F811
    """S1 / a brain host inside Docker cannot bind-mount its own path (the daemon resolves it on the host).
    The launcher copies the agent's skills under `staging_root` and mounts the copy; here the mount's source is checked
    with `docker inspect`, the script runs from /skills, and the copy is gone after `aclose()`."""
    import json
    import subprocess
    products, store, wid = workspace(tmp_path)
    package = scan_skill('refund-playbook', FILES_A)
    keep(store, wid, package)
    mine = spec_for(wid, [package], scripts=True)
    folder = os.path.basename(engine.skill_folder('refund-playbook', package['pin']))
    staging = tmp_path / 'staging'
    staging.mkdir()
    roots = WorkspaceSkillRoots(products)
    host = CodeSandboxHost(launcher=DockerSidecars(image=image, limits=LIMITS, host_id='e1-probe-' + uuid4().hex[:12],
                                                   staging_root=str(staging))).with_skills(roots.mount_for)

    async def scenario():
        key = agent_key(mine)
        host.register(key, mine)
        connector = await host.connector_for(IDENTITY, key)
        ran = await wire_client.request(connector, 'terminal', CONVERSATION,
                                        {'command': f'python3 /skills/{folder}/scripts/total.py'}, timeout=120)
        assert ran['exit_code'] == 0 and ran['stdout'].strip() == '2', ran
        written = await wire_client.request(connector, 'terminal', CONVERSATION,
                                            {'command': f'echo x > /skills/{folder}/scripts/total.py'}, timeout=120)
        assert written['exit_code'] != 0 and 'Read-only file system' in written['stderr'], written
        mounts = json.loads(subprocess.run(['docker', 'inspect', '-f', '{{json .Mounts}}', host._launcher.name],
                                           capture_output=True, text=True, check=True).stdout)
        source = next(m['Source'] for m in mounts if m['Destination'] == '/skills')
        assert source.startswith(str(staging) + '/code-sandbox/') and not source.startswith(str(products)), source
        assert not next(m for m in mounts if m['Destination'] == '/skills')['RW']
        return source
    try:
        source = asyncio.run(scenario())
        assert os.path.isdir(source)
    finally:
        asyncio.run(host.aclose())
    assert not os.path.exists(source), 'the staged copy outlived its container'
