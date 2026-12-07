"""05.24: typed title is proposal display metadata, never spec identity."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import MappingProxyType, SimpleNamespace

import pytest
from pydantic import ValidationError

from brain.build import BrainBuildDestination
from brain.proposal import BrainProposalDestination, ProposalArgs
from brain.ext.workspace import WorkspaceError, WorkspaceStore


def _action(wid, title='Support helper', key='title-operation'):
    args = {'spec': json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Answer briefly.',
                               'dials': {'max_cost_usd': 0.5}})}
    if title is not None:
        args['design_title'] = title
    return SimpleNamespace(idempotency_key=key, prepared=SimpleNamespace(tool='propose_spec',
        tool_version='1', resource_key=f'brain:workspace:{wid}:proposal', args=MappingProxyType(args)))


def _destination(store, wid):
    return BrainProposalDestination(BrainBuildDestination(store, None, tenant_id='t1', workspace_id=wid))


def test_t0524_title_destination_accepts_canonical_immutable_arguments(tmp_path):
    store = WorkspaceStore(tmp_path)
    wid = store.create('t1')
    outcome = _destination(store, wid).execute(_action(wid))
    assert json.loads(outcome.model_result)['design_title'] == 'Support helper'
    assert WorkspaceStore(tmp_path).proposal_title(wid) == 'Support helper'


@pytest.mark.parametrize('title', ['', ' ', 'x' * 129, '\x00', '\x1f', '\x7f', '\x85',
    '\ud800', 'Fake\u202elabel', 'Fake\u2066label', 'Fake\u061clabel'])
def test_t0524_title_refuses_invalid_utf8_controls_and_misleading_direction(title):
    with pytest.raises(ValidationError):
        ProposalArgs(spec='{}', design_title=title)


@pytest.mark.parametrize('title', ['Support helper', 'راهنمای پشتیبانی', 'دستیار\u200cپشتیبانی', '<b>Plain text</b>'])
def test_t0524_title_accepts_meaningful_unicode_and_plain_html_like_text(title):
    assert ProposalArgs(spec='{}', design_title=title).design_title == title


@pytest.mark.parametrize('phase', ['pending', 'committed'])
@pytest.mark.parametrize('changed_title', ['Changed label', None])
def test_t0524_same_proposal_key_refuses_changed_title_on_probe_and_recovery(tmp_path, monkeypatch, phase, changed_title):
    store = WorkspaceStore(tmp_path)
    wid = store.create('t1')
    destination = _destination(store, wid)
    action = _action(wid)
    if phase == 'pending':
        with monkeypatch.context() as fault:
            def crash(*args, **kwargs):
                raise RuntimeError('before receipt')
            fault.setattr(store, 'record_event', crash)
            with pytest.raises(RuntimeError, match='before receipt'):
                destination.execute(action)
        assert store.proposal_title(wid) is None
    else:
        destination.execute(action)
    root = store._find(wid)
    before = {str(p.relative_to(root)): p.read_bytes() for p in root.rglob('*') if p.is_file()}
    reopened = _destination(WorkspaceStore(tmp_path), wid)
    changed = _action(wid, changed_title)
    for method in (reopened.has_recovery, reopened.recover, reopened.execute):
        with pytest.raises(WorkspaceError, match='different content'):
            method(changed)
    assert before == {str(p.relative_to(root)): p.read_bytes() for p in root.rglob('*') if p.is_file()}
    reopened.execute(action)
    assert WorkspaceStore(tmp_path).proposal_title(wid) == 'Support helper'
    reopened.execute(_action(wid, 'Later model name', key='later'))
    reopened.execute(action)
    assert WorkspaceStore(tmp_path).proposal_title(wid) == 'Later model name'


def test_t0524_pending_title_get_is_read_only_and_recovery_preserves_person_rename(tmp_path, monkeypatch):
    from agentogami.contracts import Principal
    from agentogami.hosts.agent_home import _display_name
    from agentogami.hosts.product import ProductServices, principal_binding
    actor = Principal(client_id='title-client', tenant_id='t1', subject_id='u1', kind='user', scopes=set())
    products = ProductServices(tmp_path)
    wid = products.create(actor)
    store = products.store()
    # Host destination's tenant-only fixture layout is not used for this owned workspace.
    destination = BrainProposalDestination(BrainBuildDestination(store, None, tenant_id='t1', workspace_id=wid,
        principal=actor, budget_ceiling=0.5))
    with monkeypatch.context() as fault:
        def crash(*args, **kwargs):
            raise RuntimeError('before receipt')
        fault.setattr(store, 'record_event', crash)
        with pytest.raises(RuntimeError, match='before receipt'):
            destination.execute(_action(wid))
    root = store._find(wid)
    before = {str(p.relative_to(root)): p.read_bytes() for p in root.rglob('*') if p.is_file()}
    assert _display_name(products, actor, wid) == 'New agent'
    assert before == {str(p.relative_to(root)): p.read_bytes() for p in root.rglob('*') if p.is_file()}
    store.set_agent_name(wid, name='Person name', principal=principal_binding(actor))
    reopened = ProductServices(tmp_path)
    retry = BrainProposalDestination(BrainBuildDestination(reopened.store(), None, tenant_id='t1', workspace_id=wid,
        principal=actor, budget_ceiling=0.5))
    assert retry.has_recovery(_action(wid))
    retry.recover(_action(wid))
    assert reopened.store().proposal_title(wid) == 'Support helper'
    assert _display_name(reopened, actor, wid) == 'Person name'
    assert len(reopened.store()._events(wid)) == 1


def test_t0524_person_rename_racing_proposal_is_preserved_across_store_restart(tmp_path, monkeypatch):
    from agentogami.contracts import Principal
    from agentogami.hosts.agent_home import _display_name
    from agentogami.hosts.product import ProductServices, principal_binding
    actor = Principal(client_id='title-race', tenant_id='t1', subject_id='u1', kind='user', scopes=set())
    products = ProductServices(tmp_path)
    wid = products.create(actor)
    store = products.store()
    destination = BrainProposalDestination(BrainBuildDestination(store, None, tenant_id='t1', workspace_id=wid,
        principal=actor, budget_ceiling=0.5))
    entered, release, renaming = Event(), Event(), Event()
    real_record = store.record_event
    def held_record(*args, **kwargs):
        entered.set()
        assert release.wait(10), 'rename was never started'
        return real_record(*args, **kwargs)
    def rename():
        renaming.set()
        return WorkspaceStore(tmp_path).set_agent_name(wid, name='Person wins', principal=principal_binding(actor))
    with monkeypatch.context() as fault, ThreadPoolExecutor(max_workers=2) as pool:
        fault.setattr(store, 'record_event', held_record)
        proposing = pool.submit(destination.execute, _action(wid))
        assert entered.wait(10), 'proposal never reached publication'
        naming = pool.submit(rename)
        assert renaming.wait(10)
        release.set()
        proposing.result(timeout=10)
        assert naming.result(timeout=10) == 'Person wins'
    assert _display_name(ProductServices(tmp_path), actor, wid) == 'Person wins'


def test_t0524_legacy_proposals_stay_valid_and_do_not_mint_a_title(tmp_path):
    store = WorkspaceStore(tmp_path)
    wid = store.create('t1')
    destination = _destination(store, wid)
    action = _action(wid, None)
    outcome = destination.execute(action)
    assert 'design_title' not in json.loads(outcome.model_result)
    assert store.proposal_title(wid) is None
    assert destination.recover(action).model_result == outcome.model_result
    with pytest.raises(WorkspaceError, match='different content'):
        destination.execute(_action(wid))


@pytest.mark.parametrize('record', ['intent', 'receipt'])
def test_t0524_recovery_and_projection_revalidate_durable_title_text(tmp_path, monkeypatch, record):
    store = WorkspaceStore(tmp_path)
    wid = store.create('t1')
    destination = _destination(store, wid)
    if record == 'intent':
        with monkeypatch.context() as fault:
            def crash(*args, **kwargs):
                raise RuntimeError('before receipt')
            fault.setattr(store, 'record_event', crash)
            with pytest.raises(RuntimeError, match='before receipt'):
                destination.execute(_action(wid))
        path = store._find(wid) / '.proposal-write.json'
        intent = json.loads(path.read_bytes())
        intent['facts']['design_title'] = 'Misleading\u202elabel'
        shown = json.loads(intent['result'])
        shown['design_title'] = intent['facts']['design_title']
        intent['result'] = json.dumps(shown)
        path.write_text(store._proposal_document(intent), encoding='utf-8')
        assert store.proposal_title(wid) is None
        with pytest.raises(WorkspaceError, match='unreadable proposal intent'):
            destination.recover(_action(wid))
        assert store._events(wid) == []
    else:
        destination.execute(_action(wid))
        [event] = store._events(wid)
        event['payload']['design_title'] = 'Misleading\u202elabel'
        shown = json.loads(event['payload']['model_result'])
        shown['design_title'] = event['payload']['design_title']
        event['payload']['model_result'] = json.dumps(shown)
        path = store._find(wid) / 'events.jsonl'
        path.write_text(json.dumps(event) + '\n', encoding='utf-8')
        with pytest.raises(WorkspaceError, match='unreadable proposal receipt'):
            store.proposal_title(wid)
