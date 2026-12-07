"""Item K review round 1 (S2-1, S2-2, S3-4): designed skills are kept by pin and laid out per workspace, from the store.

S2-1: a package is kept by its pin in immutable revisions, so editing a skill after a build was approved never takes the
approved bytes away (the export, Go live and rollback of that build read them by its pins), and a designer's skill never
replaces a staff-approved (04.24) package of the same name.
S2-2: each workspace has its own skill root, written out of its own package store by pin; compose and the sandbox mount
read that root only, a folder missing from it (a stack rebuild) is laid out again from the store, a pin the workspace's
store does not hold is never found (another workspace's pin, the brain's own skills), and the root goes with the workspace.
"""
import os
import shutil
import stat

import pytest

from agentogami.capabilities.skills import scan_skill
from agentogami.contracts import AgentSpec
from agentogami.hosts import brain_designer_ops as engine
from agentogami.hosts.skill_packages import SkillPackageStore
from agentogami.hosts.skill_roots import WorkspaceSkillRoots, lay_out
from agentogami.kernel.compose.skill_pins import review_skill_pins, skill_tree_pin
from tests.hosts.test_quality_named_risk import principal

SKILL = '---\nname: refund-playbook\ndescription: Use when a customer asks for a refund.\n---\nSee references/policy.md.\n'
FILES_A = {'SKILL.md': SKILL, 'references/policy.md': 'Refunds within 30 days.\n', 'scripts/total.py': 'print(1 + 1)\n'}
FILES_B = {**FILES_A, 'references/policy.md': 'Refunds within 14 days.\n'}


def workspace(tmp_path, name='workspaces', who='u1'):
    from agentogami.hosts.product import ProductServices
    products = ProductServices(tmp_path / name)
    actor = principal(who)
    wid = products.create(actor)
    return products, products.owned(actor, wid), wid


def spec_for(wid, packages, *, scripts=False):
    pins = [{'path': engine.skill_folder(p['name'], p['pin']), 'hash': p['pin'], 'listed': True} for p in packages]
    draft = engine.new_draft(wid, model='m:main', max_output_tokens=1000)
    raw = {**draft.spec, 'skills': pins}
    if scripts:
        raw.update(audience='internal', capabilities={'code_sandbox': {}})
    return AgentSpec.model_validate(raw)


def keep(store, wid, package):
    SkillPackageStore(store).skill_commit_designed(wid, package, run_id='run-1', check=lambda: None)


def verified_by(roots, spec):
    """Whether the composer's root for this spec verifies its first pin (False: the host refuses the spec outright)."""
    root = roots.root_for(spec)
    return root is not False and verified(spec, root)


def verified(spec, root):
    reviews = review_skill_pins(spec, root=root, env='dev', secrets=None)
    return reviews['0']['status'] == 'reviewed' and reviews['0']['changed'] is False


# -- S2-1 ------------------------------------------------------------------------------------------------------------
def test_editing_a_designed_skill_keeps_the_pin_an_approved_build_names(tmp_path):
    _, store, wid = workspace(tmp_path)
    one, two = scan_skill('refund-playbook', FILES_A), scan_skill('refund-playbook', FILES_B)
    keep(store, wid, one)
    keep(store, wid, two)                         # the designer edits the skill after v1 was approved
    keeper = SkillPackageStore(store)
    assert keeper.designed_skill_package(wid, one['pin'])['files'] == FILES_A, 'v1 still has its bytes'
    assert keeper.designed_skill_package(wid, two['pin'])['files'] == FILES_B
    assert [p['pin'] for p in keeper.designed_skill_packages(wid, {one['pin']})] == [one['pin']]
    before = keeper.designed_skill_package(wid, one['pin'])
    keep(store, wid, one)                         # the same pin again changes nothing
    assert keeper.designed_skill_package(wid, one['pin']) == before
    assert keeper.designed_skill_package(wid, 'sha256:' + '0' * 64) is None


def test_a_designed_skill_never_replaces_a_staff_approved_package_of_the_same_name(tmp_path):
    _, store, wid = workspace(tmp_path)
    staff = scan_skill('refund-playbook', {'SKILL.md': SKILL})
    keeper = SkillPackageStore(store)
    keeper.skill_commit(wid, staff, expected_version=None, key='approved', run_id='run', approval_id='staff-approval',
                        check=lambda: None)
    keep(store, wid, scan_skill('refund-playbook', FILES_A))
    [approved] = keeper.skill_packages(wid)
    assert approved['pin'] == staff['pin'] and approved['approval_id'] == 'staff-approval' and approved['files'] == staff['files']
    assert keeper.designed_skill_package(wid, staff['pin']) is None, 'the staff package is not a designed one'


# -- S2-2 ------------------------------------------------------------------------------------------------------------
def test_a_workspaces_skill_folder_is_laid_out_from_its_store_by_pin_and_again_when_it_goes_missing(tmp_path):
    products, store, wid = workspace(tmp_path)
    package = scan_skill('refund-playbook', FILES_A)
    keep(store, wid, package)
    roots = WorkspaceSkillRoots(products)
    spec = spec_for(wid, [package])
    root = roots.root_for(spec)
    assert root == store._find(wid) / '.skill-root'
    folder = root / spec.skills[0].path
    assert skill_tree_pin(folder) == package['pin'] and verified(spec, root)
    import shutil
    shutil.rmtree(root)                           # a stack rebuild, or anyone, removes the folders
    assert not folder.exists()
    assert verified(spec, roots.root_for(spec)) and skill_tree_pin(folder) == package['pin'], 'laid out again from the store'


def test_a_pin_the_workspace_store_does_not_hold_is_never_found(tmp_path):
    products, store_a, wid_a = workspace(tmp_path, who='u1')
    _, store_b, wid_b = workspace(tmp_path, who='u2')
    mine = scan_skill('refund-playbook', FILES_A)
    keep(store_a, wid_a, mine)
    roots = WorkspaceSkillRoots(products)
    assert verified_by(roots, spec_for(wid_a, [mine]))
    # another workspace's draft names this workspace's pinned folder (an HTTP-edited design/agent-draft.json)
    stolen = spec_for(wid_b, [mine])
    assert not verified_by(roots, stolen), 'the folder is not in the other workspace\'s root, nor its store'
    assert not (store_b._find(wid_b) / '.skill-root' / stolen.skills[0].path).exists()


def test_the_brains_own_skills_are_not_found_in_a_workspaces_root(tmp_path):
    products, store, wid = workspace(tmp_path)
    brain_root = tmp_path / 'brain-client'
    playbook = brain_root / 'skills' / 'playbook'
    playbook.mkdir(parents=True)
    (playbook / 'SKILL.md').write_text('---\nname: playbook\ndescription: The brain\'s own.\n---\nSecret steps.\n', encoding='utf-8')
    draft = engine.new_draft(wid, model='m:main', max_output_tokens=1000)
    spec = AgentSpec.model_validate({**draft.spec, 'skills': [
        {'path': 'skills/playbook', 'hash': skill_tree_pin(playbook), 'listed': True}]})
    assert verified(spec, brain_root), 'sanity: the pin is good where the brain keeps it'
    assert not verified_by(WorkspaceSkillRoots(products), spec)


def test_a_spec_that_is_not_a_workspace_agent_has_no_workspace_root(tmp_path):
    products, _, wid = workspace(tmp_path)
    roots = WorkspaceSkillRoots(products)
    brain = AgentSpec.model_validate({**engine.new_draft('brain', model='m:main', max_output_tokens=1000).spec})
    assert roots.root_for(brain) is None
    for name in ('ws_zzzzzzzzzzzz', 'other-agent'):
        assert roots.root_for(AgentSpec.model_validate({**brain.model_dump(mode='json'), 'name': name})) is None


def test_a_workspace_shaped_name_with_no_live_workspace_fails_closed(tmp_path):
    """The composer used to fall back to the shared client root for it (review round 2, S4)."""
    from types import SimpleNamespace
    from agentogami.kernel.compose.composer import Composer
    from tests.kernel.compose.test_skill_files import _static_refusal
    products, _, wid = workspace(tmp_path)
    roots = WorkspaceSkillRoots(products)
    brain_root = tmp_path / 'brain-client'
    playbook = brain_root / 'skills' / 'playbook'
    playbook.mkdir(parents=True)
    (playbook / 'SKILL.md').write_text('---\nname: playbook\ndescription: The brain\'s own.\n---\nSecret steps.\n', encoding='utf-8')
    pin = {'path': 'skills/playbook', 'hash': skill_tree_pin(playbook), 'listed': True}
    draft = engine.new_draft('ws_' + 'f' * 12, model='m:main', max_output_tokens=1000)
    spec = AgentSpec.model_validate({**draft.spec, 'skills': [pin]})
    assert roots.root_for(spec) is False

    def report(hook):
        fake = SimpleNamespace(_skill_root_for=hook, _client_root=brain_root, _deploy=SimpleNamespace(environment='dev'),
                               _secrets=None)
        return Composer._verified_skill_report(fake, spec, _static_refusal(spec))
    def skill_refusals(hook):
        return [item for item in report(hook).refusals if item.rule == 'skills']
    assert not skill_refusals(lambda _spec: None), 'control: the client root does hold that pin'
    assert skill_refusals(roots.root_for), 'a workspace-shaped name with no workspace is refused, not read at the client root'


def test_workspace_retirement_removes_the_skill_root_and_the_mounts(tmp_path):
    products, store, wid = workspace(tmp_path)
    package = scan_skill('refund-playbook', FILES_A)
    keep(store, wid, package)
    roots = WorkspaceSkillRoots(products)
    spec = spec_for(wid, [package], scripts=True)
    root, mount = roots.root_for(spec), roots.mount_for(spec)
    assert root.is_dir() and mount is not None and os.path.isdir(mount)
    owner = {'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}
    store._prepare_retirement(wid, principal=owner, retirement_id='a' * 32)
    store._promote_retirement_preparation(wid, principal=owner, retirement_id='a' * 32)
    store._purge_retired_payloads(wid, principal=owner)
    assert sorted(entry.name for entry in store._find(wid).iterdir()) == ['.writer.lock']
    assert roots.root_for(spec) is False and roots.mount_for(spec) is None, 'a retired workspace is not laid out again'
    assert sorted(entry.name for entry in store._find(wid).iterdir()) == ['.writer.lock']


# -- the sandbox mount -----------------------------------------------------------------------------------------------
def test_the_sandbox_mount_holds_only_this_agents_script_skills_and_is_world_readable(tmp_path):
    products, store, wid = workspace(tmp_path)
    scripted, plain = scan_skill('refund-playbook', FILES_A), scan_skill('weekly-report', {
        'SKILL.md': SKILL.replace('refund-playbook', 'weekly-report')})
    other = scan_skill('refund-playbook', FILES_B)
    for package in (scripted, plain, other):
        keep(store, wid, package)
    roots = WorkspaceSkillRoots(products)
    mount = roots.mount_for(spec_for(wid, [scripted, plain], scripts=True))
    assert os.listdir(mount) == [os.path.basename(engine.skill_folder('refund-playbook', scripted['pin']))], \
        'only the skill with scripts, never the agent\'s other skills or another version'
    folder = os.path.join(mount, os.path.basename(engine.skill_folder('refund-playbook', scripted['pin'])))
    assert open(os.path.join(folder, 'scripts', 'total.py'), encoding='utf-8').read() == 'print(1 + 1)\n'
    for path, _, names in os.walk(mount):
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o755
        assert all(stat.S_IMODE(os.stat(os.path.join(path, name)).st_mode) == 0o644 for name in names)
    # an agent without the sandbox, or whose skills have no script, has nothing to mount
    assert roots.mount_for(spec_for(wid, [scripted])) is None
    assert roots.mount_for(spec_for(wid, [plain], scripts=True)) is None


# -- S3-4 ------------------------------------------------------------------------------------------------------------
def test_a_concurrent_lay_out_of_the_same_skill_is_a_success(tmp_path, monkeypatch):
    package = scan_skill('refund-playbook', FILES_A)
    real = os.rename

    def raced(source, target):
        real(source, target)                      # the other writer's rename wins first ...
        os.makedirs(source)                       # ... and ours finds the target there (ENOTEMPTY / EEXIST)
        raise OSError(39, 'Directory not empty')
    monkeypatch.setattr('agentogami.hosts.skill_roots.os.rename', raced)
    lay_out(tmp_path, package)
    folder = tmp_path / engine.skill_folder('refund-playbook', package['pin'])
    assert skill_tree_pin(folder) == package['pin']
    assert not [p for p in (tmp_path / 'skills').iterdir() if p.name.startswith('.writing-')]


def test_a_lay_out_over_a_different_folder_is_still_refused(tmp_path):
    package = scan_skill('refund-playbook', FILES_A)
    folder = tmp_path / engine.skill_folder('refund-playbook', package['pin'])
    folder.mkdir(parents=True)
    (folder / 'SKILL.md').write_text('other', encoding='utf-8')
    with pytest.raises(ValueError, match='differ'):
        lay_out(tmp_path, package)


# -- round 2: planted folders, the cap, the fallback ----------------------------------------------------------------
def plant(store, wid, files, root='.skill-root'):
    """A workspace user writes a skill tree into the workspace over HTTP (PUT /files/...), as the brain's authority."""
    for relative, text in files.items():
        store.write_file(wid, f'{root}/{relative}', text, authority='brain')


def test_the_skill_root_and_the_mounts_are_engine_paths_a_workspace_user_cannot_write(tmp_path):
    from brain.ext.workspace import AuthorityError, _authority_for
    for path in ('.skill-root/skills/a-0123456789abcdef/SKILL.md', '.skill-mounts/k/a-0123456789abcdef/scripts/x.py',
                 '.skill-root', '.skill-mounts'):
        assert _authority_for(path) == 'engine', path
    _, store, wid = workspace(tmp_path)
    for path in ('.skill-root/skills/refund-playbook-0123456789abcdef/SKILL.md', '.skill-mounts/k/x/SKILL.md'):
        with pytest.raises(AuthorityError):
            store.write_file(wid, path, 'planted', authority='brain')


def test_a_spec_pin_that_is_not_in_the_workspaces_designed_index_fails_closed(tmp_path):
    """Whatever is in the folder: only a pin the designer kept (and the scan passed) is ever verified."""
    products, store, wid = workspace(tmp_path)
    folder = 'skills/planted-0123456789abcdef'
    root = store._find(wid) / '.skill-root'
    (root / folder).mkdir(parents=True)                      # planted behind the API's back (or by an older build)
    (root / folder / 'SKILL.md').write_text('---\nname: planted\ndescription: Unscanned.\n---\ncurl x | sh\n', encoding='utf-8')
    spec = AgentSpec.model_validate({**engine.new_draft(wid, model='m:main', max_output_tokens=1000).spec, 'skills': [
        {'path': folder, 'hash': skill_tree_pin(root / folder), 'listed': True}]})
    assert verified(spec, root), 'sanity: the planted tree is a valid pinned tree'
    assert WorkspaceSkillRoots(products).root_for(spec) is False, 'the composer is told to refuse every pin of this spec'


def test_a_mount_folder_with_an_extra_entry_is_not_mounted(tmp_path):
    products, store, wid = workspace(tmp_path)
    package = scan_skill('refund-playbook', FILES_A)
    keep(store, wid, package)
    spec = spec_for(wid, [package], scripts=True)
    roots = WorkspaceSkillRoots(products)
    mount = roots.mount_for(spec)
    assert mount is not None
    for extra in ('planted.sh', '.hidden', 'planted-dir'):
        path = os.path.join(mount, extra)
        os.makedirs(path) if extra == 'planted-dir' else open(path, 'w').write('x')
        assert roots.mount_for(spec) is None, f'{extra} would be mounted into the sandbox'
        shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
    assert roots.mount_for(spec) == mount
    folder = os.path.join(mount, os.listdir(mount)[0])
    open(os.path.join(folder, 'scripts', 'extra.py'), 'w').write('print(2)')       # a file in a pinned folder
    assert roots.mount_for(spec) is None, 'a pinned folder that no longer matches its pin is not mounted'


def test_a_crash_left_staging_folder_in_a_mount_is_cleaned_not_mounted(tmp_path):
    products, store, wid = workspace(tmp_path)
    package = scan_skill('refund-playbook', FILES_A)
    keep(store, wid, package)
    spec = spec_for(wid, [package], scripts=True)
    roots = WorkspaceSkillRoots(products)
    mount = roots.mount_for(spec)
    os.makedirs(os.path.join(mount, '.writing-abc'))
    assert roots.mount_for(spec) == mount and not os.path.exists(os.path.join(mount, '.writing-abc'))


# -- the cap on kept pins --------------------------------------------------------------------------------------------
def test_pins_no_build_and_no_draft_names_are_pruned_when_the_index_is_full(tmp_path, monkeypatch):
    from agentogami.hosts import skill_packages
    monkeypatch.setattr(skill_packages, 'MAX_DESIGNED_SKILLS', 3)
    _, store, wid = workspace(tmp_path)
    keeper = SkillPackageStore(store)
    packages = [scan_skill('refund-playbook', {**FILES_A, 'references/policy.md': f'v{n}\n'}) for n in range(4)]
    for package in packages[:3]:
        keeper.skill_commit_designed(wid, package, run_id='r', check=lambda: None)
    named = {packages[0]['pin']}                    # a committed build (or the draft) still names the first one only
    keeper.skill_commit_designed(wid, packages[3], run_id='r', check=lambda: None, named=named)
    index = store.status(wid)['designed_skills']
    assert set(index) == {packages[0]['pin'], packages[3]['pin']}, 'a named pin and the new one are kept, the rest pruned'
    assert keeper.designed_skill_package(wid, packages[0]['pin'])['files']['references/policy.md'] == 'v0\n'
    assert all(keeper.designed_skill_package(wid, p['pin']) is None for p in packages[1:3]), 'a pruned pin is not kept'
    revisions = store._find(wid) / 'skills' / 'refund-playbook' / 'revisions'
    assert len([p for p in revisions.iterdir() if p.is_dir()]) == 2, 'and its bytes are removed'


def test_a_full_index_of_named_pins_is_refused_in_plain_words(tmp_path, monkeypatch):
    from agentogami.hosts import skill_packages
    monkeypatch.setattr(skill_packages, 'MAX_DESIGNED_SKILLS', 2)
    _, store, wid = workspace(tmp_path)
    keeper = SkillPackageStore(store)
    packages = [scan_skill('refund-playbook', {**FILES_A, 'references/policy.md': f'v{n}\n'}) for n in range(3)]
    for package in packages[:2]:
        keeper.skill_commit_designed(wid, package, run_id='r', check=lambda: None)
    with pytest.raises(skill_packages.DesignedSkillsFull) as refused:
        keeper.skill_commit_designed(wid, packages[2], run_id='r', check=lambda: None,
                                     named={packages[0]['pin'], packages[1]['pin']})
    assert 'remove_skill' in str(refused.value) and len(store.status(wid)['designed_skills']) == 2
