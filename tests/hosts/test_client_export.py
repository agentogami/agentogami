"""05.44 bounded export: committed snapshots, scoped ownership, refs only."""
import asyncio
import hashlib
import io
import json
import zipfile

import pytest
from test_api import ALICE, BOB, CAROL, api_client, api_db, no_network, on_the_host, serving
from wiring_harness import settings_for

from agentogami.contracts import AuthorizedAction, OutcomeKind, RunIdentity, Scope
from brain.build import build_agent
from agentogami.hosts.buildspec_destination import _KernelBuildDestination
from agentogami.hosts.product import ProductServices
from agentogami.kernel.dispatch.prepare import prepare_write
from agentogami.kernel.dispatch.tool_context import ClientToolContext


pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


async def committed(api, *, proposal=None, skill=None):
    response = await api.client.post('/api/sessions/export-owner/runs', headers=ALICE,
        json={'input': 'design', 'request_key': 'export-owner'})
    async with api.host.units(Scope.system(api.kernel.spec_ref.client_id)) as uow:
        run = await uow.runs.get(response.json()['run_id'])
    products = ProductServices(api.kernel.client.root / 'workspaces')
    wid = products.create(run.principal)
    store = products.owned(run.principal, wid)
    client = api.kernel.client
    if skill is not None:
        from dataclasses import replace
        from agentogami.contracts import LocalSkillSpec
        from agentogami.hosts.skill_packages import SkillPackageStore
        SkillPackageStore(store).skill_commit(wid, skill, expected_version=None,
            key='approved-skill', run_id=run.run_id, approval_id='skill-approval', check=lambda: None)
        source = client.root / 'skills' / skill['name']
        source.mkdir(parents=True)
        for name, text in skill['files'].items():
            target = source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding='utf-8', newline='\n')
        client = replace(client, spec=client.spec.model_copy(update={'skills': (
            LocalSkillSpec(path='skills/'+skill['name'], hash=skill['pin'], listed=True),)}))
        proposal = {'v': 1, 'toggles': {'skills': True}, 'system_prompt': 'APPROVED SKILLED AGENT'}
    content = json.dumps(proposal or {'v': 1, 'toggles': {}, 'system_prompt': 'APPROVED EXPORT INSTRUCTIONS'})
    store.write_file(wid, 'design/proposed-spec.json', content, authority='brain')
    destination = _KernelBuildDestination(products, api.kernel._spec_routes, run.principal, wid,
        client=client)
    identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id,
        run_id=run.run_id, root_run_id=run.root_run_id, parent_run_id=None, segment_id='export-build',
        generation=run.generation, policy_revision=run.policy_revision)
    prepared = await prepare_write(identity, build_agent.spec, tool_call_id='export-build',
        args={'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()},
        context=ClientToolContext(destination))
    outcome = await destination.execute_async(AuthorizedAction(prepared=prepared, approval_id='approved-build',
        reservation_id=None, generation=run.generation, idempotency_key='export-build'))
    assert outcome.kind is OutcomeKind.SUCCESS, outcome
    return products, store, wid, run.principal


@pytest.mark.postgres
def test_t0544_committed_export_loads_checks_and_omits_private_workspace(api_db, tmp_path_factory):
    from agentogami.hosts.check import check_client, render_json
    from agentogami.hosts.client import load_client
    from agentogami.adapters.secrets import EnvSecretResolver

    path = tmp_path_factory.mktemp('e')
    root = api_client(path)

    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            _, store, wid, _ = await committed(api)
            store.write_file(wid, 'design/proposed-spec.json', 'PENDING UNAPPROVED PROPOSAL', authority='brain')
            private = store._find(wid)
            for name in ('transcript.txt', 'vault-private.json', 'unapproved-sibling.txt'):
                (private / name).write_text('PLANTED PRIVATE WORKSPACE PAYLOAD', encoding='utf-8')
            response = await api.client.post(f'/api/workspaces/{wid}/export', headers=ALICE,
                json={'client': 'export-demo', 'audience': 'customer'})
            assert response.status_code == 200, response.text
            assert response.headers['content-type'] == 'application/zip'
            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                assert not any('..' in name.split('/') or name.startswith('/') for name in archive.namelist())
                assert all(b'PLANTED PRIVATE' not in archive.read(name) and b'PENDING UNAPPROVED' not in archive.read(name)
                    for name in archive.namelist())
                archive.extractall(path / 'unpacked')
            project = path / 'unpacked'
            loaded = load_client(project, 'dev')
            assert loaded.spec.instructions == 'APPROVED EXPORT INSTRUCTIONS'
            assert loaded.spec.tools.modules == ()
            assert json.loads((project / 'agent.yaml').read_text())['audience'] == 'customer'
            report = json.loads(render_json(await asyncio.to_thread(check_client, project, 'dev', EnvSecretResolver({}))))
            assert report['validation']['refusals'] == [], report
            assert report['ok'] is False
            exported = json.loads((project / 'export-report.json').read_text())
            assert exported['check'] == report
            assert exported['ready'] is False
            assert exported['spec_ref'] == store.status(wid)['spec_ref']
            lines = (project / '.env.example').read_text().splitlines()
            assert lines and all(line.startswith('AGENTOGAMI_SECRET_') and line.endswith('=') for line in lines)
            assert 'agentogami' in (project / 'pyproject.toml').read_text()

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0544_export_zip_excludes_platform_deployment_authority(api_db, tmp_path_factory):
    from agentogami.kernel.compose.deploy import DeploySpec
    path = tmp_path_factory.mktemp('export-isolation')
    root = api_client(path)

    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            _, _, wid, _ = await committed(api)
            source = api.kernel.client.deploy.model_dump(mode='json')
            selected = source['providers']['anthropic']
            required_model = next(iter(api.kernel.client.spec.models.values())).model.split(':', 1)[1]
            selected['models']['unused-platform-model'] = next(iter(selected['models'].values()))
            source['providers']['unused-platform-provider'] = {**selected,
                'api_key': {'secret': 'platform-unused-provider-key'}}
            source['credentials'] = {'active_key_id': 'platform-key',
                'keys': {'platform-key': {'secret': 'platform-sealing-key'}}}
            source['state'] = {'postgres_dsn': {'secret': 'platform-database'}}
            source['channels'] = ['customer']
            source['budget'] = {'principal_day': {'amount': 987654, 'currency': 'USD'}}
            # Change the captured platform object only; authentication continues
            # through the real host's previously installed token table.
            object.__setattr__(api.kernel.client, 'deploy', DeploySpec.model_validate(source))
            response = await api.client.post(f'/api/workspaces/{wid}/export', headers=ALICE,
                json={'client': 'isolated-export', 'audience': 'customer'})
            assert response.status_code == 200, response.text
            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                for environment in ('dev', 'prod'):
                    deployment = json.loads(archive.read(f'deploy/{environment}.yaml'))
                    assert deployment['identity']['tokens'] == [], 'platform identities escaped into project ZIP'
                    assert deployment['credentials'] is None
                    assert deployment['state'] == {'postgres_dsn': {'secret': 'postgres_dsn'}}
                    assert set(deployment['providers']) == {'anthropic'}
                    provider = deployment['providers']['anthropic']
                    assert set(provider['models']) == {required_model}
                    assert provider['api_key'] == selected['api_key']
                    assert deployment['channels'] == ['authenticated_api']
                    assert deployment['budget'] == {'principal_day': None, 'self_test_cap': None}   # Platform cap not exported
                payload = b'\n'.join(archive.read(name) for name in archive.namelist())
                for forbidden in (b'tokens/alice', b'tokens/bob', b'tokens/carol', b'tokens/ops',
                        b'platform-sealing-key', b'platform-database', b'platform-unused-provider-key',
                        b'unused-platform-provider', b'unused-platform-model'):
                    assert forbidden not in payload
                assert archive.read('.env.example') == b'AGENTOGAMI_SECRET_ASSIST_MINIMAL_DEV_ANTHROPIC=\nAGENTOGAMI_SECRET_POSTGRES_DSN=\n'
                report = json.loads(archive.read('export-report.json'))
                assert report['ready'] is False
                assert 'identity' in report['operator_action']

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0544_export_authenticates_owner_before_body_and_requires_committed_binding(api_db, tmp_path_factory):
    from agentogami.hosts.client_export import ClientExport
    from starlette.exceptions import HTTPException
    path = tmp_path_factory.mktemp('a')
    root = api_client(path)

    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            products, store, wid, principal = await committed(api)
            url = f'/api/workspaces/{wid}/export'
            body = {'client': 'scoped-export', 'audience': 'customer'}
            assert (await api.client.post(url, content=b'invalid')).status_code == 401
            for who in (BOB, CAROL):
                assert (await api.client.post(url, headers=who, content=b'invalid')).status_code == 404
            foreign = principal.model_copy(update={'client_id': 'another-client'})
            with pytest.raises(HTTPException) as refused:
                await ClientExport(api.kernel, products).export(foreign, wid, **body, channels=())
            assert refused.value.status_code == 404
            assert (await api.client.post(url, headers=ALICE, json={**body, 'subject_id': 'u2'})).status_code == 422
            empty = products.create(principal)
            assert (await api.client.post(f'/api/workspaces/{empty}/export', headers=ALICE, json=body)).status_code == 409
            for field in ('spec_ref', 'build_keys'):
                status = store.status(wid)
                prior = status.pop(field)
                store._write_status(wid, status)
                assert (await api.client.post(url, headers=ALICE, json=body)).status_code == 409
                status[field] = prior
                store._write_status(wid, status)

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('boundary', ['snapshot', 'render', 'owner-after-render'])
def test_t0544_export_refuses_changed_binding_after_each_await(api_db, tmp_path_factory, monkeypatch, boundary):
    from agentogami.hosts import client_export
    path = tmp_path_factory.mktemp('c')
    root = api_client(path)

    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            _, store, wid, _ = await committed(api)

            def change():
                status = store.status(wid)
                if boundary == 'owner-after-render':
                    status['principal']['subject_id'] = 'changed-owner'
                else:
                    status['spec_current'] += 1
                store._write_status(wid, status)

            if boundary == 'snapshot':
                composer = api.kernel._spec_routes.composer
                original = composer._snapshot

                async def changed(*args, **kwargs):
                    result = await original(*args, **kwargs)
                    change()
                    return result
                monkeypatch.setattr(composer, '_snapshot', changed)
            else:
                original = client_export.render_project

                def changed(*args, **kwargs):  # runs in the render thread, before the final recheck
                    result = original(*args, **kwargs)
                    change()
                    return result
                monkeypatch.setattr(client_export, 'render_project', changed)
            response = await api.client.post(f'/api/workspaces/{wid}/export', headers=ALICE,
                json={'client': 'changed-export', 'audience': 'customer'})
            assert response.status_code == (404 if boundary == 'owner-after-render' else 409), response.text
            assert response.headers['content-type'] == 'application/json'
            assert not (store._find(wid) / '.export-staging').exists()

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('damage', ['none', 'unpublished', 'changed', 'missing', 'hardlink', 'junction', 'provenance'])
def test_t0544_export_uses_complete_approved_skill_bytes_or_refuses(api_db, tmp_path_factory, damage):
    import os
    from agentogami.capabilities.skills import scan_skill
    from agentogami.hosts.skill_packages import SkillPackageStore
    from agentogami.kernel.compose.skill_pins import skill_tree_pin
    path = tmp_path_factory.mktemp('s')
    root = api_client(path)
    package = scan_skill('report', {'SKILL.md': '---\nname: report\ndescription: Approved report\n---\nFollow this approved procedure.\n'})

    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            _, store, wid, _ = await committed(api, skill=package)
            packages = SkillPackageStore(store)
            source = packages.skill_package_root(wid, 'report')
            if damage == 'unpublished':
                status = store.status(wid)
                status['skill_packages'] = {}
                store._write_status(wid, status)
            elif damage == 'changed':
                (source/'SKILL.md').write_text('UNAPPROVED CHANGE', encoding='utf-8')
            elif damage == 'missing':
                (source/'SKILL.md').unlink()
            elif damage == 'hardlink':
                os.link(source/'SKILL.md', path/'hardlinked-skill')
            elif damage == 'junction':
                import subprocess
                from pathlib import Path
                source = Path(str(source).removeprefix('\\\\?\\'))
                saved = source.with_name('saved-revision')
                assert source.resolve().is_relative_to(path.resolve())
                source.rename(saved)
                if os.name == 'nt':
                    subprocess.run(['cmd', '/c', 'mklink', '/J', str(source), str(saved)], check=True, capture_output=True)
                else:
                    source.symlink_to(saved, target_is_directory=True)
            elif damage == 'provenance':
                [manifest] = (store._find(wid)/'design/spec-provenance').glob('k-*.json')
                manifest.write_text('{}', encoding='utf-8')
            response = await api.client.post(f'/api/workspaces/{wid}/export', headers=ALICE,
                json={'client': 'skilled-export', 'audience': 'customer'})
            if damage == 'junction':
                assert source.resolve().is_relative_to(path.resolve())
                source.rmdir() if os.name == 'nt' else source.unlink()
            if damage != 'none':
                assert response.status_code == 409, response.text
                return
            assert response.status_code == 200, response.text
            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                assert archive.read('skills/report/SKILL.md') == package['files']['SKILL.md'].encode()
                raw = json.loads(archive.read('agent.yaml'))
                assert raw['skills'] == [{'path': 'skills/report', 'hash': package['pin'], 'listed': True}]
                assert json.loads(archive.read('export-report.json'))['structural_ok'] is True
                archive.extractall(path/'project')
            assert skill_tree_pin((path/'project/skills/report').resolve()) == package['pin']

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0544_export_refuses_compiler_deploy_declaration_instead_of_dropping_it(api_db, tmp_path_factory):
    path = tmp_path_factory.mktemp('m')
    root = api_client(path)
    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            _, _, wid, _ = await committed(api, proposal={'v': 1, 'toggles': {},
                'system_prompt': 'Approved instructions', 'skills_user_root': 'skills/unpublished'})
            response = await api.client.post(f'/api/workspaces/{wid}/export', headers=ALICE,
                json={'client': 'mapping-export', 'audience': 'customer'})
            assert response.status_code == 409, 'export silently lost deploy:skills.user_root'
            assert 'skills_user_root' in response.json()['detail']
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0544_export_domain_tools_are_owner_named_internal_only_and_validated(api_db, tmp_path_factory):
    path = tmp_path_factory.mktemp('dt')
    root = api_client(path)

    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            _, store, wid, _ = await committed(api)
            url = f'/api/workspaces/{wid}/export'
            body = {'client': 'tool-export', 'audience': 'customer', 'domain_tools': ['lookup']}
            refused = await api.client.post(url, headers=ALICE, json=body)
            assert refused.status_code == 409 and 'excluded from customer exports' in refused.json()['detail']
            internal = await api.client.post(url, headers=ALICE, json={**body, 'audience': 'internal'})
            assert internal.status_code == 409, 'an unregistered tool name must refuse, not be listed from the workspace'
            for bad in (['../x'], ['Upper'], ['a'] * 17, 'lookup'):
                assert (await api.client.post(url, headers=ALICE, json={**body, 'domain_tools': bad})).status_code == 422
            for who in (BOB, CAROL):
                assert (await api.client.post(url, headers=who, json=body)).status_code == 404
            assert not (store._find(wid) / '.export-staging').exists()

    on_the_host(root, scenario())




def test_the_exported_agent_is_named_by_what_the_person_called_it():
    """M8 (full-stack run, lane B): agent.yaml carried Studio's internal agent id (`ws_...`) as its name, which becomes the
    delivered agent's docs title, `/v1/models` id and chat page title. The name is a slug of the person's name for the agent
    (a name the spec allows); a name with no latin letters, or none, takes the project name."""
    import re
    from agentogami.hosts.client_export import exported_agent_name
    assert exported_agent_name('Blue Door FAQ', 'cafe-agent') == 'blue-door-faq'
    assert exported_agent_name('  Café — Orders & Returns!  ', 'cafe-agent') == 'cafe-orders-returns'
    assert exported_agent_name('دستیار شما', 'cafe-agent') == 'cafe-agent'
    assert exported_agent_name('', 'cafe-agent') == 'cafe-agent' and exported_agent_name(None, 'cafe-agent') == 'cafe-agent'
    long = exported_agent_name('Very long name ' * 20, 'cafe-agent')
    assert len(long) <= 50 and not long.endswith('-')
    for shown in ('Blue Door FAQ', 'x' * 300, '☃', '..', 'a_b.c'):
        name = exported_agent_name(shown, 'cafe-agent')
        assert re.fullmatch(r'[A-Za-z0-9._-]+', name) and not re.fullmatch(r'ws_[0-9a-f]{12}', name)



@pytest.mark.postgres
def test_a_named_agent_exports_under_its_name_and_an_unnamed_one_under_its_purpose(api_db, tmp_path_factory):
    from agentogami.hosts.product import principal_binding
    path = tmp_path_factory.mktemp('n')
    root = api_client(path)

    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            _, store, wid, principal = await committed(api)
            # a purpose is written: the Home card names the agent by it (D14), and so does an export that no person named
            # (D9, e2e golden bakery: it was named by the project slug, "d-faq", in the file, the chat title and the model id)
            store.write_file(wid, 'needs/user-needs.md', '- [S1] Answer questions about the cafe\n', authority='brain')
            names = {}
            for label, person_name in (('unnamed', None), ('named', 'Blue Door FAQ')):
                if person_name is not None:
                    store.set_agent_name(wid, name=person_name, principal=principal_binding(principal))
                response = await api.client.post(f'/api/workspaces/{wid}/export', headers=ALICE,
                    json={'client': 'cafe-agent', 'audience': 'customer'})
                assert response.status_code == 200, response.text
                with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                    names[label] = json.loads(archive.read('agent.yaml'))['name']
                    # provenance keeps the committed spec_ref: the internal id is for machines, not for a title
                    assert json.loads(archive.read('export-report.json'))['spec_ref']['name'] == wid
            return names, wid

    names, wid = on_the_host(root, scenario())
    assert names == {'unnamed': 'answer-questions-about-the-cafe', 'named': 'blue-door-faq'} and wid not in names.values()


@pytest.mark.postgres
def test_d661_the_export_manifest_states_the_quality_gate_it_passed_and_what_was_accepted(api_db, tmp_path_factory):
    """The gate's block (`DesignerFlow.export_gate`: the report, eligibility, the risks the client accepted on the review
    card) is written as `export-report.json`'s `quality`; an export on a deployment that does not self-test carries none."""
    from agentogami.hosts.client_export import ClientExport
    path = tmp_path_factory.mktemp('export-quality')
    root = api_client(path)

    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            products, _, wid, owner = await committed(api)
            plain = await api.client.post(f'/api/workspaces/{wid}/export', headers=ALICE,
                json={'client': 'export-demo', 'audience': 'customer'})
            assert plain.status_code == 200, plain.text
            with zipfile.ZipFile(io.BytesIO(plain.content)) as archive:
                assert 'quality' not in json.loads(archive.read('export-report.json'))
            quality = {'evaluation_id': 'ev-1', 'report_sha256': 'a' * 64, 'eligible': True,
                       'accepted_risks': ['client_requests'], 'delivered': False}
            data = await ClientExport(api.kernel, products).export(owner, wid, client='export-demo', audience='customer',
                                                                   channels=('authenticated_api',), quality=quality)
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                assert json.loads(archive.read('export-report.json'))['quality'] == quality

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_go_live_export_puts_the_main_role_on_the_chosen_managed_row_priced_on_that_row(api_db, tmp_path_factory):
    """The owner's managed choice (Models & Providers) reaches a live agent through its export: agent.yaml names the chosen deploy
    row and the exported deploy file prices it, as a Studio run assembles it. Without a choice the export is the very same bytes."""
    import yaml
    from wiring_harness import edit_yaml
    from agentogami.hosts.client_export import ClientExport
    path = tmp_path_factory.mktemp('export-model-choice')
    root = api_client(path)

    def second_row(deploy):
        row = dict(deploy['providers']['anthropic']['models']['claude-sonnet-4-6'])
        row['max_output'] = 2048
        row['prices'] = {**row['prices'], 'input': 5_000_000, 'output': 25_000_000}
        deploy['providers']['anthropic']['models']['claude-opus-4-6'] = row
    edit_yaml(root / 'deploy' / 'dev.yaml', second_row)

    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            products, store, wid, owner = await committed(api)
            export = ClientExport(api.kernel, products)
            body = dict(client='export-demo', audience='customer', channels=('authenticated_api',))
            plain, again = await export.export(owner, wid, **body), await export.export(owner, wid, **body, main_model=None)
            built = yaml.safe_load(zipfile.ZipFile(io.BytesIO(plain)).read('agent.yaml'))['models']['main']
            assert built['model'] == 'anthropic:claude-sonnet-4-6'
            chosen = await export.export(owner, wid, **body, main_model='anthropic:claude-opus-4-6')
            return plain, again, built, chosen, store.status(wid)['spec_ref']

    plain, again, built, chosen, ref = on_the_host(root, scenario())
    with zipfile.ZipFile(io.BytesIO(plain)) as one, zipfile.ZipFile(io.BytesIO(again)) as two:
        # Every file byte for byte (the archive's own timestamps are the clock's, not the content's)
        assert {name: one.read(name) for name in one.namelist()} == {name: two.read(name) for name in two.namelist()}, (
            'no choice: the export is what it was')

    with zipfile.ZipFile(io.BytesIO(chosen)) as archive:
        main = yaml.safe_load(archive.read('agent.yaml'))['models']['main']
        deploy = yaml.safe_load(archive.read('deploy/dev.yaml'))
        report = json.loads(archive.read('export-report.json'))
    assert main['model'] == 'anthropic:claude-opus-4-6' and main['max_output_tokens'] == min(built['max_output_tokens'], 2048)
    row = deploy['providers']['anthropic']['models']['claude-opus-4-6']
    assert (row['prices']['input'], row['prices']['output']) == (5_000_000, 25_000_000), 'priced on the chosen row'
    assert report['spec_ref'] == ref, 'the export still names the build it packaged'
    assert report['check']['validation']['refusals'] == []
