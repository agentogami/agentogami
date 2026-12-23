"""W7b (B1-01): when a scaffold's tests pass in the task sandbox (the engine-counted verdict, W4), the engine
registers it with no client card: it writes the tool as its generated module in the client root, named by the hash of
its declaration (the exact files tested), and the passing test's event names the module. The designer offers set_tool
only the modules this workspace's own passing tests registered. propose_domain_tool tells the brain the module up front, or
why the scaffold cannot be a tool of a delivered agent."""
import json

import pytest

from agentogami import custom_tools
from agentogami.hosts.custom_tools import module_for, stage

MANIFEST = {'name': 'lookup_order', 'version': 1, 'purpose': 'Look up one order', 'side_effects': False,
            'secret_refs': [], 'egress': [], 'dependencies': [], 'reads': [], 'writes': [], 'traces_to': []}
CODE = 'def lookup_order(order_id: int) -> dict:\n    return {"id": order_id}\n'
TESTS = ('def test_happy():\n    assert lookup_order(1) == {"id": 1}\n'
         'def test_rejects_bad():\n    assert lookup_order(0) == {"id": 0}\n')
HASH = 'sha256:' + 'c' * 64


def test_stage_writes_the_content_addressed_module_once(tmp_path):
    module = stage(tmp_path, MANIFEST, CODE, HASH)
    assert module == module_for(MANIFEST, CODE, HASH)
    path = tmp_path / 'src' / module / '__init__.py'
    assert custom_tools.read_declaration(module, path.read_text(encoding='utf-8'))['code'] == CODE
    assert stage(tmp_path, MANIFEST, CODE, HASH) == module, 'registering the same files again is the same module'
    path.write_text(path.read_text(encoding='utf-8') + '# changed\n', encoding='utf-8')
    with pytest.raises(ValueError, match='differs'):
        stage(tmp_path, MANIFEST, CODE, HASH)


def test_stage_refuses_a_scaffold_that_cannot_be_a_delivered_tool_and_writes_nothing(tmp_path):
    with pytest.raises(ValueError, match='changes things'):
        stage(tmp_path, {**MANIFEST, 'side_effects': True}, CODE, HASH)
    assert not (tmp_path / 'src').exists()


def _workspace(tmp_path):
    from brain.ext.workspace import WorkspaceStore
    store = WorkspaceStore(tmp_path / 'ws')
    return store, store.create('client')


def test_the_designer_offers_only_modules_this_workspaces_passing_tests_registered(tmp_path):
    from brain.domain_tool_destination import staged_modules
    store, wid = _workspace(tmp_path)
    other, other_wid = _workspace(tmp_path / 'other')
    module = custom_tools.PREFIX + 'd' * 64
    assert staged_modules(store, wid) == ()
    store.record_event(wid, 'sandbox_tests_failed', {'tool': 'lookup_order', 'version': 1, 'op_id': 'a'})
    store.record_event(wid, 'sandbox_tests_passed', {'tool': 'lookup_order', 'version': 1, 'op_id': 'b',
                                                     'not_a_tool': 'it changes things'})
    assert staged_modules(store, wid) == ()
    store.record_event(wid, 'sandbox_tests_passed', {'tool': 'lookup_order', 'version': 1, 'op_id': 'c', 'module': module})
    store.record_event(wid, 'sandbox_tests_passed', {'tool': 'lookup_order', 'version': 1, 'op_id': 'd', 'module': 'brain.kernel'})
    assert staged_modules(store, wid) == (module,)
    assert staged_modules(other, other_wid) == ()


def test_set_tool_switches_on_a_registered_module_and_names_the_way_to_one_when_refused():
    from brain.designer_ops import Defaults, SetTool
    from agentogami.hosts.brain_designer_ops import _apply_one, new_draft, parse_spec
    module = custom_tools.PREFIX + 'e' * 64
    spec = parse_spec(new_draft('agent', model='fixture:model', max_output_tokens=1000).spec)
    evidence = {'kind': 'client_words', 'text': 'look up orders'}
    op = SetTool.model_validate({'op': 'set_tool', 'module': module, 'evidence': evidence})
    with pytest.raises(ValueError) as refused:
        _apply_one(spec, op, Defaults())
    assert 'test_scaffold' in str(refused.value) and 'reviewed and approved separately' not in str(refused.value)
    changed, *_ = _apply_one(spec, op, Defaults(tool_modules=(module,)))
    assert changed.tools.modules == (module,)


@pytest.mark.parametrize('manifest,expected', [(MANIFEST, 'module'), ({**MANIFEST, 'side_effects': True}, 'changes things')])
def test_propose_domain_tool_names_the_module_or_why_it_cannot_ship(tmp_path, manifest, expected):
    from types import SimpleNamespace
    from brain.domain_tool_destination import BrainDomainToolDestination
    store, wid = _workspace(tmp_path)
    destination = BrainDomainToolDestination(SimpleNamespace(store=store, workspace_id=wid, _status=lambda wid: None),
                                             registrar=module_for)
    # a side-effecting scaffold must name its idempotency in its tests (SCAFFOLD-SAFETY 4.3) before anything else
    tests = TESTS + ('# idempotent: keyed by the order\n' if manifest['side_effects'] else '')
    args = {'name': 'lookup_order', 'code': CODE, 'tests': tests, 'manifest': json.dumps(manifest)}
    action = SimpleNamespace(prepared=SimpleNamespace(args=args, tool='propose_domain_tool', tool_version='1',
                                                      resource_key=destination.resource('lookup_order')))
    result = json.loads(destination.execute(action).model_result)
    text = result['next']
    assert 'approves exactly' not in text and 'Go live cannot serve it' not in text and 'cannot register' not in text
    if expected == 'module':
        from brain.ext.scaffold import approval_hash
        assert result['module'] == module_for(manifest, CODE, approval_hash(store, wid, 'lookup_order', 1))
        assert result['module'] in text and 'set_tool' in text and 'test_scaffold' in text
    else:
        assert 'module' not in result and 'changes things' in text


def _propose(store, wid, manifest, code=CODE):
    from types import SimpleNamespace
    from brain.domain_tool_destination import BrainDomainToolDestination
    destination = BrainDomainToolDestination(SimpleNamespace(store=store, workspace_id=wid, _status=lambda wid: None),
                                             registrar=module_for)
    args = {'name': 'lookup_order', 'code': code, 'tests': TESTS, 'manifest': json.dumps(manifest)}
    return destination.execute(SimpleNamespace(prepared=SimpleNamespace(
        args=args, tool='propose_domain_tool', tool_version='1', resource_key=destination.resource('lookup_order'))))


def test_propose_domain_tool_numbers_a_manifest_without_a_version_and_says_so(tmp_path):
    """The first call of a real build leaves the version out. The platform gives the tool its next free number, writes it in the
    manifest the approval hash covers, and says it in the result; the same files sent again are the same version."""
    from brain.ext.scaffold import approval_hash
    store, wid = _workspace(tmp_path)
    unnumbered = {key: value for key, value in MANIFEST.items() if key != 'version'}
    first = json.loads(_propose(store, wid, unnumbered).model_result)
    assert first['ok'] is True and first['version'] == 1 and 'version 1' in first['version_note']
    assert json.loads(store.read_file(wid, 'tools/lookup_order/v1/manifest.json')) == MANIFEST
    assert first['approval_hash'] == approval_hash(store, wid, 'lookup_order', 1)
    again = json.loads(_propose(store, wid, unnumbered).model_result)
    assert again['version'] == 1 and again['approval_hash'] == first['approval_hash']
    changed = json.loads(_propose(store, wid, unnumbered, code=CODE.replace('"id"', '"order"')).model_result)
    assert changed['version'] == 2, 'other code is a new version: v1 stays as it was approved'
    assert store.read_file(wid, 'tools/lookup_order/v1/tool.py') == CODE


def test_propose_domain_tool_still_refuses_an_unreadable_version_and_other_files_under_a_stated_one(tmp_path):
    store, wid = _workspace(tmp_path)
    refused = _propose(store, wid, {**MANIFEST, 'version': 'latest'})
    assert 'REFUSED' in refused.model_result and 'version' in refused.model_result
    assert 'version_note' not in json.loads(_propose(store, wid, MANIFEST).model_result)
    other = _propose(store, wid, MANIFEST, code=CODE.replace('"id"', '"order"'))
    assert 'immutable' in other.model_result and store.read_file(wid, 'tools/lookup_order/v1/tool.py') == CODE


def test_the_tools_card_shows_a_tool_registered_by_its_passing_test(tmp_path):
    """The Studio tools card (list_scaffolded) reads registration from the engine's passing-test event, so it never says
    "awaiting your approval" for a tool that needs none."""
    import hashlib
    from brain.ext.scaffold import list_scaffolded, scaffold_tool
    store, wid = _workspace(tmp_path)
    scaffold_tool(store, wid, 'lookup_order', CODE, TESTS, MANIFEST)
    base = store._find(wid) / 'tools/lookup_order/v1'
    snapshot = {name: hashlib.sha256((base / name).read_bytes()).hexdigest()
                for name in ('manifest.json', 'tool.py', 'test_tool.py')}
    store.record_event(wid, 'sandbox_tests_passed', {'tool': 'lookup_order', 'version': 1, 'op_id': 'a',
                                                     'snapshot': snapshot})
    [card] = list_scaffolded(store, wid)
    assert card['tests_passed'] is True and card['registered'] is False
    store.record_event(wid, 'sandbox_tests_passed', {'tool': 'lookup_order', 'version': 1, 'op_id': 'b',
                                                     'snapshot': snapshot, 'module': custom_tools.PREFIX + 'a' * 64})
    [card] = list_scaffolded(store, wid)
    assert card['registered'] is True


def _snapshot(manifest=MANIFEST, code=CODE):
    return {'files': {'manifest.json': {'content': json.dumps(manifest)}, 'tool.py': {'content': code},
                      'test_tool.py': {'content': TESTS}}}


def test_the_engine_registers_a_passing_scaffold_or_says_why_not(tmp_path):
    from agentogami.hosts.scaffold_execution import ScaffoldExecution
    from agentogami.hosts.scaffold_registration import reviewed_hash
    execution = ScaffoldExecution(None, client_root=tmp_path)
    registered = execution._register(_snapshot())
    assert registered == {'module': module_for(MANIFEST, CODE, reviewed_hash(_snapshot()))}
    assert (tmp_path / 'src' / registered['module'] / '__init__.py').is_file()
    assert 'changes things' in execution._register(_snapshot({**MANIFEST, 'side_effects': True}))['not_a_tool']
    assert ScaffoldExecution(None)._register(_snapshot()) == {}, 'a host that does not register custom tools'


def test_a_save_error_is_a_plain_reason_so_a_retry_of_the_passing_test_does_not_fail_the_same_way(tmp_path, monkeypatch):
    """W7b review (3): the passing test's publication records why the tool was not registered instead of failing; a file
    error raised from it would fail the test's completion on every retry."""
    from agentogami.hosts import custom_tools as host
    from agentogami.hosts.scaffold_execution import ScaffoldExecution
    def full(*args, **kwargs):
        raise OSError(28, 'No space left on device')
    monkeypatch.setattr(host, 'stage', full)
    reason = ScaffoldExecution(None, client_root=tmp_path)._register(_snapshot())['not_a_tool']
    assert 'could not save' in reason and 'No space' not in reason
