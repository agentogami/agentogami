"""S2 / the code sandbox in every delivery door. Each door gets the same sidecar (hosts/sandbox_service.py) and
refuses the same things: a customer agent with the capability, the capability beside `exec` or `tasks`, the `operator`
profile without the capability, and a sidecar image that is not pinned by digest.

Go live is here; the code export and the appliance follow in the same file. Docker and HTTP are the stand-ins of
test_golive_deployer.py; the real containers are tests/hosts/test_code_sandbox_doors_docker.py.
"""
import json
import re
from pathlib import Path

import pytest
import yaml

from test_golive_deployer import WID, Docker, compose_of, deployer_of, enqueue, export_zip, state  # noqa: F401
from agentogami.hosts.golive_deployer import DeployerConfig

IMAGE = 'agentogami-code-sandbox@sha256:' + 'e' * 64
SERVICE = 'sandbox'


def sandbox_export(**over):
    return export_zip(audience='internal', capabilities={'code_sandbox': {}}, profile='operator', knowledge=False, **over)


def serve(tmp_path, data=None, **config):
    deployer = deployer_of(tmp_path, **({'sandbox_image': IMAGE} | config))
    rid = enqueue(deployer, data=data if data is not None else sandbox_export(), audience='internal')
    deployer.tick()
    return deployer, rid


# --- Go live ---------------------------------------------------------------------------------------------------------


def test_go_live_serves_an_internal_code_sandbox_agent_with_a_sidecar_that_holds_no_secret(tmp_path):
    deployer, rid = serve(tmp_path)
    assert state(deployer).status == 'live', state(deployer).reason
    compose = compose_of(deployer, rid)
    sidecar = compose['services'][SERVICE]
    assert sidecar['image'] == IMAGE and sidecar['pull_policy'] == 'never'
    assert sidecar['user'] == '0:0' and sidecar['cap_drop'] == ['ALL']
    assert sorted(sidecar['cap_add']) == ['CHOWN', 'KILL', 'SETGID', 'SETUID']
    assert 'no-new-privileges:true' in sidecar['security_opt'] and sidecar['read_only'] is True
    assert sidecar['network_mode'] == 'none' and sidecar['ipc'] == 'none'
    assert sidecar['sysctls'] == {'kernel.shm_rmid_forced': 1, 'fs.mqueue.queues_max': 0} and sidecar['stop_signal'] == 'SIGKILL'
    assert sidecar['tmpfs'] == [f'/work:rw,nosuid,nodev,size={256 << 20},mode=0711']
    assert sidecar['pids_limit'] == 256 and sidecar['mem_limit'] == sidecar['memswap_limit'] == 1 << 30
    assert sidecar['cpus'] == 1.0
    project = deployer.config.home / WID / 'versions' / rid / 'project'
    assert sidecar['volumes'] == ['sandbox-socket:/run/agentogami-sandbox', f'{project}/skills:/skills:ro']
    assert (project / 'skills').is_dir(), 'the mount\'s source exists, so Docker never creates it as root'
    # the sidecar holds no secret: no env file, no environment, no network, no secret volume
    assert not ({'env_file', 'environment', 'networks', 'secrets', 'ports', 'extra_hosts', 'configs'} & set(sidecar))
    shown = json.dumps(sidecar)
    for forbidden in ('app.env', 'db.env', 'providers.env', 'secrets', 'AGENTOGAMI_', '/data', ':/client'):
        assert forbidden not in shown, forbidden
    # the socket volume is shared with the app only
    users = sorted(name for name, svc in compose['services'].items()
                   if any(str(v).startswith('sandbox-socket:') for v in svc.get('volumes', [])))
    assert users == sorted([SERVICE, 'aklive-aaaaaaaaaaaa-app'])
    app = compose['services']['aklive-aaaaaaaaaaaa-app']
    assert app['environment'] == {'AGENTOGAMI_CODE_SANDBOX_SOCKET': '/run/agentogami-sandbox/sandbox.sock',
                                  'AGENTOGAMI_MCP_ALLOW_PRIVATE_NETWORK': '0',   # item C: Go live forces the flag off
                                  'AGENTOGAMI_OTHER_VERSION_WAIT_S': '10'}      # golive_switch.py: another version's questions wait
    assert app['depends_on'][SERVICE] == {'condition': 'service_healthy'}
    assert 'sandbox-socket' not in json.dumps(compose['services']['migrate'])
    assert compose['volumes']['sandbox-socket'] == {}
    published = {name: svc['ports'] for name, svc in compose['services'].items() if svc.get('ports')}
    assert list(published) == ['ui'], 'the sidecar publishes nothing'


def test_an_agent_without_the_code_sandbox_gets_no_sidecar_and_no_socket(tmp_path):
    deployer = deployer_of(tmp_path, sandbox_image=IMAGE)
    rid = enqueue(deployer)
    deployer.tick()
    compose = compose_of(deployer, rid)
    assert SERVICE not in compose['services'] and 'sandbox-socket' not in compose['volumes']
    assert 'AGENTOGAMI_CODE_SANDBOX_SOCKET' not in json.dumps(compose)


@pytest.mark.parametrize('case, reason', [
    # a customer agent never runs code
    (dict(data=export_zip(audience='customer', capabilities={'code_sandbox': {}}, profile='operator', knowledge=False),
          audience='customer'), 'internal'),
    # exec and tasks stay refused on Go live, alone and beside the new capability
    (dict(data=export_zip(audience='internal', capabilities={'exec': {}}), audience='internal'), 'sandbox'),
    (dict(data=export_zip(audience='internal', capabilities={'tasks': {}}), audience='internal'), 'sandbox'),
    (dict(data=export_zip(audience='internal', capabilities={'code_sandbox': {}, 'exec': {}}, profile='operator',
                          knowledge=False), audience='internal'), 'sandbox'),
    (dict(data=export_zip(audience='internal', capabilities={'code_sandbox': {}, 'tasks': {}}, profile='operator',
                          knowledge=False), audience='internal'), 'sandbox'),
    # the operator profile belongs only to an agent with the capability
    (dict(data=export_zip(audience='internal', capabilities={}, profile='operator', knowledge=False),
          audience='internal'), 'operator profile'),
])
def test_what_a_door_must_not_serve_is_refused_by_name(tmp_path, case, reason):
    deployer = deployer_of(tmp_path, sandbox_image=IMAGE)
    enqueue(deployer, **case)
    deployer.tick()
    failed = state(deployer)
    assert failed.status == 'failed' and reason in failed.reason, failed.reason
    assert not deployer.docker.compose_files('up'), 'nothing is started for a refused export'


def test_a_server_without_a_pinned_sidecar_image_refuses_the_agent_by_name(tmp_path):
    deployer = deployer_of(tmp_path)           # no sandbox_image in the config
    enqueue(deployer, data=sandbox_export(), audience='internal')
    deployer.tick()
    failed = state(deployer)
    assert failed.status == 'failed' and 'code sandbox image' in failed.reason and 'sandbox_image' in failed.reason
    assert not deployer.docker.compose_files('up')


@pytest.mark.parametrize('image', ['agentogami-code-sandbox:latest', 'agentogami-code-sandbox', 'x@sha256:abc', 'sha256:' + 'e' * 63,
                                   'evil;rm -rf /@sha256:' + 'e' * 64])
def test_a_sidecar_image_not_pinned_by_digest_is_not_a_config(tmp_path, image):
    from test_golive_deployer import config_of
    with pytest.raises(ValueError):
        config_of(tmp_path, sandbox_image=image)


# --- the code export -------------------------------------------------------------------------------------------------

from test_client_export_guards import export_inputs, render, staging  # noqa: E402,F401  (fixtures)
from test_client_export_sources import respec  # noqa: E402
from agentogami.hosts.client_export import ExportRefused  # noqa: E402


def test_the_export_of_an_internal_code_sandbox_agent_checks_clean_and_says_so_in_words(export_inputs):
    import io, zipfile
    spec, deploy = export_inputs
    spec = respec(spec, audience='internal', profile='operator', capabilities={'code_sandbox': {}})
    with zipfile.ZipFile(io.BytesIO(render((spec, deploy)))) as archive:
        agent = json.loads(archive.read('agent.yaml'))
        report = json.loads(archive.read('export-report.json'))
        readme = archive.read('README.md').decode()
    assert agent['capabilities'] == {'code_sandbox': {}} and agent['profile'] == 'operator'
    assert report['structural_ok'] is True, report
    assert 'a private code sandbox' in readme


@pytest.mark.parametrize('change, reason', [
    (dict(audience='customer', profile='act', capabilities={'code_sandbox': {}}), 'only to an explicitly internal agent'),
    (dict(audience='internal', profile='operator', capabilities={'code_sandbox': {}, 'exec': {'timeout_s': 30.0}, 'tasks': {}}),
     'never exported beside execution or tasks'),
    (dict(audience='internal', profile='operator', capabilities={}), 'operator profile is exported only with'),
])
def test_the_export_refuses_what_no_door_may_carry(export_inputs, change, reason):
    spec, deploy = export_inputs
    with pytest.raises(ExportRefused, match=reason):
        render((respec(spec, **change), deploy))


# --- agentogami package: the export's compose file and runbook ---------------------------------------------------------

from test_package import _compose, _package, _tree_text, assets, project  # noqa: E402,F401  (fixtures and helpers)

SANDBOX_IMAGE = 'agentogami-code-sandbox@sha256:' + 'c' * 64


def _make_sandboxed(project, *, audience='internal', **extra):
    agent = project / 'agent.yaml'
    raw = yaml.safe_load(agent.read_text())
    raw.update(audience=audience, profile='operator' if audience == 'internal' else raw['profile'],
               capabilities={**(raw.get('capabilities') or {}), 'code_sandbox': {}}, **extra)
    agent.write_text(yaml.safe_dump(raw))


def test_the_package_of_a_code_sandbox_agent_carries_the_sidecar_and_the_runbook_explains_it(project, assets, tmp_path, capsys):
    _make_sandboxed(project)
    code, out = _package(project, assets, tmp_path, '--sandbox-image', SANDBOX_IMAGE)
    assert code == 0, capsys.readouterr().err
    compose = _compose(out)
    assert set(compose['services']) == {'app', 'postgres', 'ui', 'sandbox'}
    sidecar = compose['services']['sandbox']
    assert sidecar['image'] == SANDBOX_IMAGE and sidecar['network_mode'] == 'none' and sidecar['read_only'] is True
    assert sidecar['user'] == '0:0' and sidecar['cap_drop'] == ['ALL'] and sorted(sidecar['cap_add']) == [
        'CHOWN', 'KILL', 'SETGID', 'SETUID']
    assert 'no-new-privileges:true' in sidecar['security_opt'] and sidecar['stop_signal'] == 'SIGKILL'
    assert sidecar['sysctls'] == {'kernel.shm_rmid_forced': 1, 'fs.mqueue.queues_max': 0}
    assert sidecar['volumes'] == ['sandbox-socket:/run/agentogami-sandbox', './project/skills:/skills:ro']
    assert not ({'env_file', 'environment', 'networks', 'ports', 'secrets'} & set(sidecar)), 'the sidecar holds no secret'
    app = compose['services']['app']
    assert app['environment'] == {'AGENTOGAMI_CODE_SANDBOX_SOCKET': '/run/agentogami-sandbox/sandbox.sock'}
    assert app['depends_on']['sandbox'] == {'condition': 'service_healthy'}
    assert 'cap_add' not in app and app['env_file'] == ['app.env']
    assert (out / 'project' / 'skills').is_dir()
    runbook = (out / 'RUNBOOK.md').read_text()
    assert 'not enabled by this package' not in runbook
    for words in ('private code sandbox', 'no internet', 'docker load', 'deploy/code-sandbox', 'THIRD_PARTY_NOTICES',
                  SANDBOX_IMAGE, 'sandbox/files'):
        assert words in runbook, words
    assert json.loads((out / 'package.json').read_text())['images']['sandbox'] == SANDBOX_IMAGE


def test_a_package_without_the_code_sandbox_has_no_sidecar_and_the_runbook_says_it_is_not_enabled(project, assets, tmp_path):
    code, out = _package(project, assets, tmp_path)
    assert code == 0
    assert set(_compose(out)['services']) == {'app', 'postgres', 'ui'}
    assert 'Run code in a sandbox is not enabled by this package' in (out / 'RUNBOOK.md').read_text()
    assert 'sandbox' not in json.loads((out / 'package.json').read_text())['images']


@pytest.mark.parametrize('image', [None, 'agentogami-code-sandbox:latest', 'agentogami-code-sandbox',
                                   'x@sha256:' + 'c' * 63, 'sha256:' + 'c' * 64])
def test_a_sandbox_agent_is_not_packaged_without_a_sidecar_image_pinned_by_digest(project, assets, tmp_path, capsys, image):
    _make_sandboxed(project)
    code, out = _package(project, assets, tmp_path, *(['--sandbox-image', image] if image else []))
    assert code != 0 and '--sandbox-image' in capsys.readouterr().err
    assert not out.exists() or not any(out.iterdir()), 'nothing is written'


def test_a_sandbox_image_is_refused_for_an_agent_that_has_no_sandbox(project, assets, tmp_path, capsys):
    code, out = _package(project, assets, tmp_path, '--sandbox-image', SANDBOX_IMAGE)
    assert code != 0 and 'no code sandbox' in capsys.readouterr().err


def test_a_customer_agent_with_the_code_sandbox_is_not_packaged(project, assets, tmp_path, capsys):
    _make_sandboxed(project, audience='customer')
    code, out = _package(project, assets, tmp_path, '--sandbox-image', SANDBOX_IMAGE)
    assert code != 0 and 'never runs code' in capsys.readouterr().err
    assert not out.exists() or not any(out.iterdir())


# --- the appliance: one container for an agent without code, a companion sandbox container for one with it -------------

from test_appliance_build import Docker as FakeDocker  # noqa: E402
from test_appliance_build import agent, make, ok_smoke, saver, source, ui_dist  # noqa: E402,F401  (fixtures and helpers)
from agentogami.hosts.appliance_build import BuildError  # noqa: E402


def _agent_files(folder, *, audience='internal', profile='operator', capabilities=None, skills=False):
    raw = yaml.safe_load((folder / 'agent.yaml').read_text())
    raw.update(audience=audience, profile=profile, capabilities=capabilities if capabilities is not None else {'code_sandbox': {}})
    (folder / 'agent.yaml').write_text(yaml.safe_dump(raw))
    report = json.loads((folder / 'export-report.json').read_text())
    report['audience'] = audience
    (folder / 'export-report.json').write_text(json.dumps(report))
    if skills:
        (folder / 'skills' / 'report' / 'scripts').mkdir(parents=True)
        (folder / 'skills' / 'report' / 'SKILL.md').write_text('---\nname: report\ndescription: d\n---\nRun scripts/total.py\n')
        (folder / 'skills' / 'report' / 'scripts' / 'total.py').write_text('print(1)\n')


@pytest.mark.parametrize('kind', ['exec', 'tasks', 'customer', 'operator-alone', 'with-exec'])
def test_the_appliance_build_refuses_what_go_live_refuses_before_any_docker_call(agent, source, ui_dist, tmp_path, kind):
    # B1-07: the build imported only `unpack` and never asked what the agent may carry.
    _agent_files(agent, **{
        'exec': dict(capabilities={'exec': {}}), 'tasks': dict(capabilities={'tasks': {}}),
        'customer': dict(audience='customer', profile='act'), 'operator-alone': dict(capabilities={}),
        'with-exec': dict(capabilities={'code_sandbox': {}, 'exec': {}})}[kind])
    docker = FakeDocker()
    with pytest.raises(BuildError) as refused:
        make(agent, tmp_path / 'out', source, ui_dist, docker, **({} if kind in ('exec', 'tasks') else {'sandbox_image': IMAGE}))
    assert any(word in refused.value.message for word in ('sandbox', 'operator profile', 'internal')), refused.value.message
    assert docker.calls == [] and not (tmp_path / 'out').exists(), 'nothing was built or written'


def test_a_sandbox_agent_is_not_built_without_the_sidecar_image_and_names_what_is_missing(agent, source, ui_dist, tmp_path):
    _agent_files(agent)
    docker = FakeDocker()
    with pytest.raises(BuildError) as refused:
        make(agent, tmp_path / 'out', source, ui_dist, docker)
    assert 'sandbox_image' in refused.value.message and docker.calls == []
    with pytest.raises(BuildError) as unpinned:
        make(agent, tmp_path / 'out', source, ui_dist, docker, sandbox_image='agentogami-code-sandbox:latest')
    assert 'pinned' in unpinned.value.message and docker.calls == []
    missing = FakeDocker(**{'inspect --format {{.Id}} ' + IMAGE: (1, 'No such image')})
    with pytest.raises(BuildError) as gone:
        make(agent, tmp_path / 'out', source, ui_dist, missing, sandbox_image=IMAGE)
    assert 'not on this machine' in gone.value.message
    assert not missing.ran('save') and not list((tmp_path / 'out').glob('*.tar.gz'))


def test_an_agent_with_code_ships_a_companion_sandbox_and_a_compose_file_that_runs_both(agent, source, ui_dist, tmp_path):
    _agent_files(agent, skills=True)
    docker = FakeDocker(**{'exec -i': (0, json.dumps({'result': {'exit_code': 0, 'stdout': '1\n', 'stderr': ''}}))})
    saved = []

    def save(tag, archive, **kwargs):
        saved.append((tag, kwargs.get('also')))
        return saver()(tag, archive)

    made = make(agent, tmp_path / 'out', source, ui_dist, docker, sandbox_image=IMAGE, save=save)
    companion = 'agentogami-answer-bakery-customers-questions-sandbox:a1e9afaaf431'
    # the companion image is the sidecar image with this agent's own skills baked in, read-only at /skills at run time
    assert docker.ran('create', IMAGE) and docker.ran('commit') and docker.ran('rm', '-f')
    copy = docker.ran('cp')[0]
    assert copy[1].endswith('/skills/.') and copy[2].endswith(':/skills')
    assert docker.ran('commit')[0][-1] == companion
    # one archive carries both images
    assert saved == [(made.tag, (companion,))]
    compose = yaml.safe_load((made.out / 'compose.yaml').read_text())
    service = 'answer-bakery-customers-questions'
    assert set(compose['services']) == {service, 'https', 'sandbox'}
    sidecar = compose['services']['sandbox']
    assert sidecar['image'] == companion and sidecar['network_mode'] == 'none' and sidecar['read_only'] is True
    assert sidecar['cap_drop'] == ['ALL'] and sorted(sidecar['cap_add']) == ['CHOWN', 'KILL', 'SETGID', 'SETUID']
    assert sidecar['volumes'] == ['sandbox-socket:/run/agentogami-sandbox'], 'skills are in the image, not in a folder to copy'
    assert not ({'env_file', 'environment', 'networks', 'ports'} & set(sidecar))
    assert sidecar['sysctls'] == {'kernel.shm_rmid_forced': 1, 'fs.mqueue.queues_max': 0}
    app = compose['services'][service]
    assert app['environment']['AGENTOGAMI_CODE_SANDBOX_SOCKET'] == '/run/agentogami-sandbox/sandbox.sock'
    assert 'sandbox-socket:/run/agentogami-sandbox' in app['volumes'] and app['depends_on']['sandbox'] == {'condition': 'service_healthy'}
    assert [name for name, svc in compose['services'].items()
            if any(str(v).startswith('sandbox-socket:') for v in svc.get('volumes', []))] == sorted([service, 'sandbox'])
    runbook = (made.out / 'RUNBOOK.md').read_text()
    assert 'private code sandbox' in runbook and 'docker compose up -d' in runbook and 'two containers' in runbook
    assert 'docker run -d' not in runbook, 'a pair is started with the compose file, never one docker run'
    # it was proved here as the client runs it: both containers, the smoke chat, the stack removed afterwards
    ups = [c for c in docker.ran('compose', 'up')]
    assert len(ups) == 1 and '--wait' in ups[0]
    assert docker.ran('compose', 'down', '-v')
    receipt = json.loads((made.out / 'receipt.json').read_text())
    assert receipt['sandbox'] == {'image': companion, 'base': IMAGE}
    # S4-2: one of the agent's own skill scripts was run in the pair, as the sandbox's conversation users run code
    [run] = docker.ran('exec', '-i')
    assert '/skills/report/scripts/total.py' in ' '.join(run) and run[run.index('-u') + 1] == '65533:65533'
    assert 'a script of the agent\'s skills ran in the sandbox' in receipt['smoke']


def test_an_agent_without_code_stays_one_container_with_no_sidecar(agent, source, ui_dist, tmp_path):
    docker = FakeDocker()
    made = make(agent, tmp_path / 'out', source, ui_dist, docker, sandbox_image=IMAGE)   # the builder always has its image
    compose = yaml.safe_load((made.out / 'compose.yaml').read_text())
    assert set(compose['services']) == {'answer-bakery-customers-questions', 'https'} and 'sandbox-socket' not in json.dumps(compose)
    assert not docker.ran('create') and not docker.ran('compose', 'up') and docker.ran('run', '-d')
    assert 'sandbox' not in json.loads((made.out / 'receipt.json').read_text())


def test_the_download_builder_passes_its_own_pinned_sandbox_image_and_never_one_from_a_request(tmp_path):
    from test_appliance_builder import FakeBuild, ask, config_of as builder_config
    from agentogami.hosts.appliance_builder import Builder
    with pytest.raises(ValueError):
        builder_config(tmp_path, sandbox_image='agentogami-code-sandbox:latest')
    for image, expected in ((IMAGE, {'sandbox_image': IMAGE}), (None, {})):
        folder = tmp_path / ('with' if image else 'without')
        folder.mkdir()
        made = FakeBuild()
        builder = Builder(builder_config(folder, **({'sandbox_image': image} if image else {})), builder=made)
        ask(builder, folder)
        assert builder.tick() == 1
        assert made.calls[0].get('sandbox_image') == expected.get('sandbox_image')


def test_the_pairs_smoke_uses_the_default_bridge_so_a_busy_dockers_address_pools_do_not_matter():
    from agentogami.hosts.appliance_build import _smoke_override
    text = _smoke_override('bakery', 'akbuild-1', 18999, 'smoke-token')
    assert 'network_mode: bridge' in text and '127.0.0.1:18999:8080' in text and 'APPLIANCE_SMOKE: "1"' in text
    assert text.count('network_mode') == 1, 'the sandbox keeps the network_mode: none of the client\'s own compose file'


def test_every_volume_the_pairs_runbook_names_exists_in_its_compose_file(agent, source, ui_dist, tmp_path):
    # S2-1: Compose prefixes a project's volumes, so the runbook's `docker run -v <service>-data:/data` (backup, restore, move)
    # named a volume that did not exist unless the pair's `data` volume has that name.
    _agent_files(agent, skills=True)
    made = make(agent, tmp_path / 'out', source, ui_dist,
                FakeDocker(**{'exec -i': (0, json.dumps({'result': {'exit_code': 0, 'stdout': '', 'stderr': ''}}))}), sandbox_image=IMAGE)
    compose = yaml.safe_load((made.out / 'compose.yaml').read_text())
    declared = {(spec or {}).get('name', name) for name, spec in compose['volumes'].items()}
    runbook = (made.out / 'RUNBOOK.md').read_text()
    named = set(re.findall(r'-v "?([a-z0-9][a-z0-9-]*-data):/data', runbook)) | set(re.findall(r'`([a-z0-9][a-z0-9-]*-data)`', runbook))
    assert named, 'the runbook names the data volume'
    assert named <= declared, (named, declared)


# --- one set of sandbox rules in every door, `agentogami check` and `agentogami package` included (S4-1) -------------------


@pytest.mark.parametrize('kind', ['operator-alone', 'beside-tasks'])
def test_package_and_check_apply_the_shared_sandbox_rules(project, assets, tmp_path, capsys, kind):
    from agentogami.hosts.check import check_client
    from agentogami.adapters.secrets import EnvSecretResolver
    agent = project / 'agent.yaml'
    raw = yaml.safe_load(agent.read_text())
    if kind == 'operator-alone':
        raw.update(audience='internal', profile='operator')
        expected = 'operator profile belongs only to an agent with the code sandbox'
    else:
        raw.update(audience='internal', profile='operator', capabilities={'code_sandbox': {}, 'tasks': {}})
        expected = 'never beside exec or tasks'
    agent.write_text(yaml.safe_dump(raw))
    report = check_client(project, 'prod', EnvSecretResolver({}))
    assert not report.ok and any(expected in item.message for item in report.file_refusals), report
    code, out = _package(project, assets, tmp_path, *(['--sandbox-image', SANDBOX_IMAGE] if kind == 'beside-tasks' else []))
    assert code != 0 and ('runs code in a sandbox' if kind == 'beside-tasks' else expected) in capsys.readouterr().err
    assert not out.exists() or not any(out.iterdir())


def test_a_static_check_still_accepts_the_brains_own_operator_profile_with_its_task_sandbox():
    from agentogami.hosts.sandbox_service import refusal
    brain = {'profile': 'operator', 'capabilities': {'exec': {}, 'tasks': {}}}
    assert refusal(brain, 'internal', door='x', delivered=False) is None
    assert refusal(brain, 'internal', door='x') is not None, 'a delivered agent never carries the brain\'s task sandbox'


def test_skill_files_reach_the_companion_image_readable_by_every_conversation_user(agent, source, ui_dist, tmp_path):
    # S4-2: `docker cp` keeps the owner and mode of the builder's files. A skill folder written 0700/0600 would be
    # unreadable to the sandbox's conversation uids, so the copy that is sent has its modes normalised (0755, 0644; 0755
    # for a script the owner could run).
    import stat as stat_module
    _agent_files(agent, skills=True)
    script = agent / 'skills' / 'report' / 'scripts' / 'total.py'
    for path, mode in ((agent / 'skills', 0o700), (agent / 'skills' / 'report', 0o700), (agent / 'skills' / 'report' / 'scripts', 0o700),
                       (agent / 'skills' / 'report' / 'SKILL.md', 0o600), (script, 0o700)):
        path.chmod(mode)
    seen = {}

    class Recording(FakeDocker):
        def __call__(self, args, *, timeout=0):
            if list(args)[:1] == ['cp']:
                source_dir = Path(list(args)[1][:-2])
                seen.update({str(p.relative_to(source_dir)): stat_module.S_IMODE(p.stat().st_mode) for p in source_dir.rglob('*')})
                seen['.'] = stat_module.S_IMODE(source_dir.stat().st_mode)
            return super().__call__(args, timeout=timeout)

    make(agent, tmp_path / 'out', source, ui_dist,
         Recording(**{'exec -i': (0, json.dumps({'result': {'exit_code': 0, 'stdout': '', 'stderr': ''}}))}), sandbox_image=IMAGE)
    assert seen == {'.': 0o755, 'report': 0o755, 'report/scripts': 0o755, 'report/SKILL.md': 0o644,
                    'report/scripts/total.py': 0o755}, seen
    assert stat_module.S_IMODE(script.stat().st_mode) == 0o700, 'the builder\'s own folder is not changed'


@pytest.mark.parametrize('exit_code, stderr', [(126, 'sh: /skills/report/scripts/total.py: Permission denied'), (127, 'No such file')])
def test_a_skill_script_the_sandbox_cannot_run_fails_the_smoke_and_nothing_is_saved(agent, source, ui_dist, tmp_path, exit_code, stderr):
    _agent_files(agent, skills=True)
    docker = FakeDocker(**{'exec -i': (0, json.dumps({'result': {'exit_code': exit_code, 'stdout': '', 'stderr': stderr}}))})
    with pytest.raises(BuildError) as refused:
        make(agent, tmp_path / 'out', source, ui_dist, docker, sandbox_image=IMAGE)
    assert 'skill' in refused.value.message
    assert not docker.ran('save') and not list((tmp_path / 'out').glob('*.tar.gz'))


# --- an agent with a custom tool runs the tool's code only in the sidecar -----------------------------------------------
def _tool_export(audience='customer'):
    from agentogami import custom_tools
    manifest = {'name': 'add', 'version': 1, 'purpose': 'Adds two numbers', 'side_effects': False, 'secret_refs': [],
                'egress': [], 'dependencies': [], 'reads': [], 'writes': [], 'traces_to': []}
    declaration = custom_tools.declaration_of(manifest, 'def add(a: int, b: int) -> dict:\n    return {"sum": a + b}\n',
                                              'sha256:' + 'a' * 64)
    module = custom_tools.module_name(declaration)
    return export_zip(audience=audience, agent_extra={'tools': {'modules': [module]}}, inventory={'custom_tools': [{'module': module}]},
                      extra={f'src/{module}/__init__.py': custom_tools.source_of(declaration)})


def test_go_live_serves_an_agent_with_a_custom_tool_with_the_sidecar_its_code_runs_in(tmp_path):
    deployer = deployer_of(tmp_path, sandbox_image=IMAGE)
    rid = enqueue(deployer, data=_tool_export())
    deployer.tick()
    assert state(deployer).status == 'live', state(deployer).reason
    compose = compose_of(deployer, rid)
    sidecar = compose['services'][SERVICE]
    assert sidecar['network_mode'] == 'none' and sidecar['read_only'] is True and sidecar['cap_drop'] == ['ALL']
    assert not ({'env_file', 'environment', 'networks', 'secrets'} & set(sidecar))
    app = compose['services']['aklive-aaaaaaaaaaaa-app']
    assert app['environment']['AGENTOGAMI_CODE_SANDBOX_SOCKET'] == '/run/agentogami-sandbox/sandbox.sock'


def test_a_server_without_a_sidecar_image_refuses_an_agent_with_a_custom_tool_by_name(tmp_path):
    deployer = deployer_of(tmp_path)           # no sandbox_image in the config
    enqueue(deployer, data=_tool_export())
    deployer.tick()
    failed = state(deployer)
    assert failed.status == 'failed' and 'its own tool' in failed.reason and 'sandbox_image' in failed.reason, failed.reason
    assert not deployer.docker.compose_files('up')
