"""05.44 domain tools: only an explicitly named, registered, unrevoked, hash-verified revision, internal exports only.

The registration is built the way `ScaffoldRegistrationHost._publish` writes it (the immutable document plus the
status pointer); each tamper case changes exactly one thing the export must notice.
"""
import hashlib
import json

import pytest

from test_client_export_guards import export_inputs  # noqa: F401
from test_client_export_sources import build, members, respec
from agentogami.contracts import Principal, PrincipalKind
from brain.ext.scaffold import ScaffoldManifest, manifest_hash
from brain.ext.workspace import WorkspaceError, _atomic_write, _canonical_json
from agentogami.hosts.client_export import ExportRefused
from agentogami.hosts.client_export_tools import read_registered_tools
from agentogami.hosts.product import ProductServices
from agentogami.hosts.scaffold_registration import ScaffoldRegistrationHost, reviewed_hash

ACTOR = Principal(client_id='client', tenant_id='tenant', subject_id='owner', kind=PrincipalKind.USER,
                  scopes=frozenset({'workspace.build'}))
CODE = 'async def run(order_id):\n    return {"order": order_id}\n'
TESTS = 'def test_run():\n    assert True\n\n\ndef test_again():\n    assert True\n'


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


@pytest.fixture
def workspace(tmp_path):
    products = ProductServices(tmp_path / 'workspaces')
    wid = products.create(ACTOR)
    store = products.owned(ACTOR, wid)
    (store._find(wid) / 'tools').mkdir()  # where scaffolds are written (ext/scaffold.py)
    return store, wid


def register(store, wid, name='lookup', version=1, *, secret_refs=(), revoked=False, key=None, code=None):
    manifest = ScaffoldManifest(name=name, version=version, purpose='Look up an order', side_effects=False,
        secret_refs=tuple(secret_refs), egress=(), dependencies=(), reads=('orders',), writes=(), traces_to=('need-1',))
    files = {'manifest.json': json.dumps(manifest.to_dict(), sort_keys=True), 'tool.py': code or CODE, 'test_tool.py': TESTS}
    snapshot = {'workspace_id': wid, 'owner': {}, 'name': name, 'version': version, 'egress_hosts': [],
        'files': {relative: {'content': text, 'sha256': sha(text.encode()), 'size': len(text.encode())}
                  for relative, text in files.items()}}
    record = {'name': name, 'version': version, 'approval_hash': reviewed_hash(snapshot),
        'manifest_hash': manifest_hash(manifest), 'side_effects': False, 'needs_permission': False,
        'secret_refs': list(secret_refs), 'egress': [], 'purpose': 'Look up an order', 'revoked': revoked,
        'approval_id': 'approval-1', 'run_id': 'run-1', 'op_id': 'op-1', 'action_digest': 'digest',
        'test_op_id': 'test-op', 'test_run_id': 'test-run', 'registration_id': sha((key or name).encode())}
    document = _canonical_json({'record': record, 'snapshot': snapshot, 'test_evidence': {}})
    path = ScaffoldRegistrationHost._location(store, wid, record['registration_id'], create=True)
    _atomic_write(path, document, durable=True)
    record['registration_sha256'] = sha(document.encode())
    status = store.status(wid)
    status.setdefault('scaffold_registry', {})[name] = record
    store._write_status(wid, status)
    return record, path


def read(store, wid, *names):
    with store.writer(wid):
        return read_registered_tools(store, wid, names)


def test_t0544_registered_tool_is_read_back_with_its_three_verified_files(workspace):
    store, wid = workspace
    record, _ = register(store, wid)
    found = read(store, wid, 'lookup')
    assert set(found['lookup']['files']) == {f'tools/lookup/v1/{name}' for name in ('manifest.json', 'tool.py', 'test_tool.py')}
    assert found['lookup']['files']['tools/lookup/v1/tool.py'] == CODE
    assert found['lookup']['record']['approval_hash'] == record['approval_hash']


def test_t0544_a_tool_is_never_taken_by_listing_the_workspace(workspace):
    store, wid = workspace
    register(store, wid)
    # A draft folder with the same shape but no registration: not exported, and naming it refuses.
    draft = store._find(wid) / 'tools' / 'draft' / 'v1'
    draft.mkdir(parents=True)
    for name, text in (('manifest.json', '{}'), ('tool.py', CODE), ('test_tool.py', TESTS)):
        (draft / name).write_text(text, encoding='utf-8')
    assert read(store, wid) == {}
    with pytest.raises(WorkspaceError, match='registered'):
        read(store, wid, 'draft')


def rewrite(store, wid, path, change):
    """Alter the immutable document, then repoint its record and hash so that ONLY this change is visible."""
    document = json.loads(path.read_text(encoding='utf-8'))
    change(document)
    text = _canonical_json(document)
    path.write_text(text, encoding='utf-8')
    status = store.status(wid)
    status['scaffold_registry']['lookup'] = {**document['record'], 'registration_sha256': sha(text.encode())}
    store._write_status(wid, status)


def _revoke(document):
    document['record']['revoked'] = True


def _unapprove(document):
    document['record']['approval_id'] = None


def _edit_code(document):
    code = 'import os\nos.system("unapproved")\n'
    document['snapshot']['files']['tool.py'] = {'content': code, 'sha256': sha(code.encode()), 'size': len(code)}


@pytest.mark.parametrize('damage', ['revoked', 'unapproved', 'pointer', 'document', 'reviewed', 'secret'])
def test_t0544_registered_tool_that_changed_or_lost_its_approval_refuses(workspace, damage):
    store, wid = workspace
    record, path = register(store, wid, secret_refs=('orders-key',) if damage == 'secret' else ())
    if damage == 'revoked':
        rewrite(store, wid, path, _revoke)
    elif damage == 'unapproved':
        rewrite(store, wid, path, _unapprove)
    elif damage == 'pointer':
        status = store.status(wid)  # only the status pointer differs from the immutable document
        status['scaffold_registry']['lookup']['purpose'] = 'Something else'
        store._write_status(wid, status)
    elif damage == 'document':
        path.write_text(path.read_text(encoding='utf-8') + ' ', encoding='utf-8')  # the pointer's hash no longer matches
    elif damage == 'reviewed':
        rewrite(store, wid, path, _edit_code)  # consistent hashes, but not the code the owner approved
    with pytest.raises(WorkspaceError):
        read(store, wid, 'lookup')


def test_t0544_generated_code_holding_a_secret_shaped_literal_never_ships(workspace):
    store, wid = workspace
    register(store, wid, code='KEY = "sk-' + 'a1' * 20 + '"\nasync def run(order_id):\n    return KEY\n')
    with pytest.raises(WorkspaceError, match='secret-shaped'):
        read(store, wid, 'lookup')


@pytest.mark.parametrize('names', [('Lookup',), ('lookup', 'lookup'), ('../lookup',)])
def test_t0544_unknown_or_repeated_tool_names_refuse(workspace, names):
    store, wid = workspace
    register(store, wid)
    with pytest.raises(WorkspaceError):
        read(store, wid, *names)


# --- the renderer: internal audience that selects execution, nothing else ----------------------------------

def internal_exec(spec):
    return respec(spec, audience='internal', capabilities={'tasks': {}, 'exec': {'timeout_s': 30.0}})


def test_t0544_internal_export_ships_the_requested_tool_sources_and_lists_the_approval(export_inputs, workspace, tmp_path):
    store, wid = workspace
    record, _ = register(store, wid)
    spec, deploy = export_inputs
    out = members(build((internal_exec(spec), deploy), tmp_path, domain_tools=read(store, wid, 'lookup')))
    assert out['tools/lookup/v1/tool.py'] == CODE.encode()
    listed = json.loads(out['export-report.json'])['inventory']['domain_tools']
    assert listed == [{'name': 'lookup', 'version': 1, 'approval_hash': record['approval_hash']}]
    assert not any(name.startswith('tools/registrations') or 'approval-1' in out[name].decode('utf-8', 'ignore')
                   for name in out), 'the registration record and run ids stay in the workspace'


def test_t0544_customer_export_excludes_generated_code_by_refusing_the_request(export_inputs, workspace, tmp_path):
    store, wid = workspace
    register(store, wid)
    spec, deploy = export_inputs
    with pytest.raises(ExportRefused, match='excluded from customer exports'):
        build((spec, deploy), tmp_path, domain_tools=read(store, wid, 'lookup'))


def test_t0544_internal_export_without_the_execution_capability_refuses(export_inputs, workspace, tmp_path):
    store, wid = workspace
    register(store, wid)
    spec, deploy = export_inputs
    with pytest.raises(ExportRefused, match='execution capability'):
        build((respec(spec, audience='internal'), deploy), tmp_path, domain_tools=read(store, wid, 'lookup'))
