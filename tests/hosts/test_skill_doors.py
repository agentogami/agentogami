"""Item K / the skills of a built agent ship in every door, byte for byte, and the scripts only where they may run.

A committed build whose spec pins a skill with the Hermes layout (SKILL.md, references/, templates/, assets/) is exported;
the code export is the zip, Go live unpacks that zip and builds its image from the `agentogami package` copy, and the
appliance unpacks it and stages the bundle. Each door's own step is run here, and each must carry every file so that the
skill tree still matches its pin where the agent is served (the host verifies it again at start, as it does every
assembly). Scripts ship only to an internal agent with the code sandbox: the sidecar's /skills mount is S2's compose file.
"""
import io
import zipfile
from types import SimpleNamespace

import pytest
from test_api import ALICE, api_client, api_db, no_network, on_the_host, serving  # noqa: F401
from wiring_harness import settings_for

from agentogami.capabilities.skills import scan_skill
from agentogami.hosts.client_export import ExportRefused, _skill_files
from agentogami.kernel.compose.skill_pins import review_skill_pins, skill_tree_pin, verified_skill_report
from tests.hosts.test_client_export import committed

pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")

SKILL = ('---\nname: refund-playbook\ndescription: Use when a customer asks for a refund.\n---\n'
         'Check the order, then follow references/policy.md.\n')
FILES = {'SKILL.md': SKILL, 'references/policy.md': 'Refunds within 30 days.\n', 'templates/reply.md': 'Dear {name},\n',
         'assets/rates.json': '{"fee": 2}\n'}


def package_of(files=None):
    return scan_skill('refund-playbook', files or FILES)


def exported(api_db, tmp_path_factory, check):
    """Build and export a committed agent that pins the skill; `check(zip bytes, path)` runs the door's step."""
    path = tmp_path_factory.mktemp('doors')
    root = api_client(path)
    package = package_of()

    async def scenario():
        async with serving(settings_for(api_db, path, root), root) as api:
            _, store, wid, _ = await committed(api, skill=package)
            response = await api.client.post(f'/api/workspaces/{wid}/export', headers=ALICE,
                json={'client': 'skilled-export', 'audience': 'customer'})
            assert response.status_code == 200, response.text
            check(response.content, path, package)

    on_the_host(root, scenario())


def folder_of(project):
    [folder] = [p for p in (project / 'skills').iterdir()]
    return folder


def assert_carried(project, package):
    folder = folder_of(project)
    for relative, text in package['files'].items():
        assert (folder / relative).read_text(encoding='utf-8') == text, f'{relative} did not arrive'
    assert skill_tree_pin(folder) == package['pin'], 'the carried tree no longer matches its pin'


def assert_served(project, package):
    """The host's own start check on that project: the pin verifies where the agent is served."""
    from agentogami.hosts.client import load_client
    client = load_client(project, 'dev')
    [pin] = client.spec.skills
    assert pin.hash == package['pin']
    reviews = review_skill_pins(client.spec, root=client.root, env=client.deploy.environment, secrets=None)
    assert reviews['0']['status'] == 'reviewed' and reviews['0']['changed'] is False


@pytest.mark.postgres
def test_the_code_export_carries_the_skill_package(api_db, tmp_path_factory):
    def door(content, path, package):
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = archive.namelist()
            archive.extractall(path / 'export')
        for relative in package['files']:
            assert any(name.endswith('/' + relative) and name.startswith('skills/refund-playbook') for name in names), relative
        assert_carried(path / 'export', package)
        assert_served(path / 'export', package)
    exported(api_db, tmp_path_factory, door)


@pytest.mark.postgres
def test_go_live_unpacks_and_builds_its_image_context_with_every_skill_file(api_db, tmp_path_factory):
    from agentogami.hosts.golive_deployer import unpack
    from agentogami.hosts.package import _copy_tree, _load

    def door(content, path, package):
        (path / 'export.zip').write_bytes(content)
        unpack(path / 'export.zip', path / 'unpacked')
        client = _load(path / 'unpacked', 'dev')            # package's first step: spec and skill pins verified (prod's URLs are the operator's to fill)
        assert client.spec.skills
        skipped, files = [], []
        _copy_tree(path / 'unpacked', path / 'context', skipped, files, root=path / 'context', filter_names=True)
        assert not [name for name in skipped if 'skills' in name or name.endswith('.md')], skipped
        assert sum('skills/' in name and name.endswith('.md') for name in files) == 3     # SKILL.md, policy.md, reply.md
        assert_carried(path / 'context', package)
        assert_served(path / 'context', package)
    exported(api_db, tmp_path_factory, door)


@pytest.mark.postgres
def test_the_appliance_unpacks_and_stages_its_bundle_with_every_skill_file(api_db, tmp_path_factory):
    from agentogami.hosts.appliance import stage_bundle
    from agentogami.hosts.appliance_build import read_agent, unpack_export

    def door(content, path, package):
        (path / 'export.zip').write_bytes(content)
        folder = unpack_export(path / 'export.zip', path / 'unpacked')
        assert read_agent(folder).name
        skipped = stage_bundle(folder, path / 'bundle')
        assert not [name for name in skipped if name.endswith('.md') or name.endswith('.json') and 'rates' in name], skipped
        assert_carried(path / 'bundle', package)
        assert_served(path / 'bundle', package)
    exported(api_db, tmp_path_factory, door)


# -- scripts ---------------------------------------------------------------------------------------------------------
SCRIPTED = package_of({**FILES, 'scripts/total.py': 'print(1 + 1)\n'})


def spec_of(*, capabilities, pin=SCRIPTED['pin']):
    return SimpleNamespace(skills=[SimpleNamespace(path='skills/refund-playbook', hash=pin)], capabilities=capabilities)


def test_scripts_ship_to_an_internal_agent_with_the_code_sandbox_only():
    shipped = _skill_files(spec_of(capabilities={'code_sandbox': {}}), [SCRIPTED], 'internal')
    assert shipped['skills/refund-playbook/scripts/total.py'] == 'print(1 + 1)\n'
    assert set(shipped) == {f'skills/refund-playbook/{path}' for path in SCRIPTED['files']}
    assert 'skills/refund-playbook/scripts/total.py' in _skill_files(spec_of(capabilities={'exec': {}}), [SCRIPTED], 'internal')
    for audience, capabilities in (('customer', {'code_sandbox': {}}), ('internal', {}), ('customer', {})):
        with pytest.raises(ExportRefused, match='scripts'):
            _skill_files(spec_of(capabilities=capabilities), [SCRIPTED], audience)


def test_a_customer_agent_keeps_the_skill_without_scripts():
    plain = package_of()
    shipped = _skill_files(spec_of(capabilities={}, pin=plain['pin']), [plain], 'customer')
    assert set(shipped) == {f'skills/refund-playbook/{path}' for path in FILES}


def test_a_package_that_does_not_match_the_pin_is_not_exported():
    with pytest.raises(ExportRefused, match='approved package'):
        _skill_files(spec_of(capabilities={}, pin='sha256:' + '0' * 64), [package_of()], 'customer')
