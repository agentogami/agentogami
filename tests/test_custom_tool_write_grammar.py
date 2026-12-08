"""WR2 ((2), (3) lifted, design sections 8.3, 8.4 and 12.2): a custom tool that DECLARES it writes.

The brain's scaffold says `side_effects: true` and the hosts it reaches (`egress`). Then its tool is the connector writes' tool:
`WRITE_UNSAFE`, every call asks the client in plain words under the deployment's one `connector.write` rule, a resource key, a
lost-response fixture; its credentials are ref names only, resolved by the host's key helper at each call. A tool that writes
without declaring it stays refused, and a read tool gets no key. Compose reads the generated module inertly and re-checks it."""
from __future__ import annotations

import json

import pytest

from agentogami import custom_tools
from agentogami.connector_recipes import CONNECTOR_WRITE_SCOPE, ConnectorWriteFixture, connector_writes, every_call
from agentogami.contracts import ApprovalNever, ApprovalWhen, EffectClass
from agentogami.kernel.compose.kept_queries import check_module_sources
from agentogami.kernel.compose.tools import gather_bindings

OWNER = {'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}
HASH = 'sha256:' + 'a' * 64
MANIFEST = {'name': 'create_order', 'version': 1, 'purpose': 'Create one order in the shop', 'side_effects': True,
            'secret_refs': ['shop_key'], 'egress': ['api.shop.example'], 'dependencies': ['httpx'], 'reads': [], 'writes': [],
            'traces_to': []}
CODE = ('import httpx\n\n'
        'def create_order(sku: str, quantity: int = 1) -> dict:\n'
        '    r = httpx.post("https://api.shop.example/v1/orders", json={"sku": sku, "quantity": quantity},\n'
        '                   headers={"X-Api-Key": secret("shop_key")})\n'
        '    r.raise_for_status()\n'
        '    return r.json()\n')


def _write(root, declaration):
    module = custom_tools.module_name(declaration)
    folder = root / 'src' / module
    folder.mkdir(parents=True)
    (folder / '__init__.py').write_text(custom_tools.source_of(declaration), encoding='utf-8', newline='\n')
    return module


def _declaration(*, code=CODE, **changes):
    return custom_tools.declaration_of({**MANIFEST, **changes}, code, HASH, OWNER)


def test_a_declared_write_is_a_write_tool_that_asks_on_every_call_with_a_resource_key_and_a_fixture(tmp_path):
    declaration = _declaration()
    assert declaration['effect'] == 'write' and declaration['secret_refs'] == ['shop_key'] and declaration['owner'] == OWNER
    module = _write(tmp_path, declaration)
    bindings, problems = gather_bindings([module], _client_root=tmp_path)
    assert problems == [] and check_module_sources(tmp_path, [module]) is True
    [tool] = bindings
    spec = tool.spec
    assert spec.effect is EffectClass.WRITE_UNSAFE, 'the API may not honour a key: a lost answer is unknown (I7)'
    assert isinstance(spec.approval, ApprovalWhen) and spec.approval.predicate is every_call and spec.untrusted
    assert spec.scopes == frozenset({CONNECTOR_WRITE_SCOPE})
    args = spec.input_model.model_validate({'sku': 'BROWNIE-1', 'quantity': 2})
    assert spec.resolve_resource(args, None) == 'custom:create_order'
    assert spec.describe(args) == ('Create one order in the shop: runs the custom tool create_order (it reaches '
        'api.shop.example), with quantity = 2; sku = "BROWNIE-1". This changes data in your system.')
    assert 'asks the client to approve' in tool.fn.__doc__ and 'never repeat' in tool.fn.__doc__
    [fixture] = tool.fixtures
    assert type(fixture) is ConnectorWriteFixture and fixture.spec == spec and fixture.callback is tool.fn
    assert connector_writes(bindings) == {'create_order'}, 'it takes the connector writes\' rule, not a rule of its own'


def test_a_read_tool_is_unchanged_in_its_shape_so_no_module_of_a_shipped_read_changes():
    read = custom_tools.declaration_of({**MANIFEST, 'side_effects': False, 'secret_refs': []}, CODE.replace('post(', 'get(')
                                       .replace('json=', 'params='), HASH)
    assert read['effect'] == 'read' and set(read) == {'v', 'name', 'version', 'purpose', 'effect', 'params', 'code', 'egress',
                                                       'source_hash'}
    [tool] = custom_tools.custom_tool(read)
    assert tool.spec.effect is EffectClass.READ and isinstance(tool.spec.approval, ApprovalNever) and not tool.fixtures
    assert connector_writes([tool]) == frozenset()


def test_a_write_the_manifest_does_not_declare_stays_refused_in_plain_words():
    """The brain's flag is not trusted in this direction: code that writes with `side_effects: false` is refused, and the
    words say how to declare it (the card and the key then follow)."""
    with pytest.raises(ValueError, match=r"changes things in the client's system but its manifest says side_effects is false.*"
                                         r"declare it") as caught:
        custom_tools.declaration_of({**MANIFEST, 'side_effects': False, 'secret_refs': []}, CODE, HASH)
    assert 'post()' in str(caught.value)


@pytest.mark.parametrize('change,words', [
    ({'egress': []}, 'names no host it reaches'),
    ({'secret_refs': ['Shop-Key']}, 'credential names'),
    ({'secret_refs': ['sk-live-0123456789abcdef0123456789abcdef']}, 'credential names'),
    ({'reads': ['resources/']}, 'workspace files'),
])
def test_a_declared_write_that_cannot_ship_says_why(change, words):
    extra = {'code': CODE + "    open('resources/x')\n"} if 'reads' in change else {}
    with pytest.raises(ValueError, match=words):
        _declaration(**change, **extra)


def test_a_key_needs_a_declared_write_and_a_known_owner():
    with pytest.raises(ValueError, match='only reads gets no credential'):
        custom_tools.declaration_of({**MANIFEST, 'side_effects': False}, CODE.replace('post(', 'get('), HASH)
    with pytest.raises(ValueError, match="which person's keys"):
        custom_tools.declaration_of(MANIFEST, CODE, HASH)
    keyless = custom_tools.declaration_of({**MANIFEST, 'secret_refs': []}, CODE.replace('secret("shop_key")', '"x"'), HASH)
    assert keyless['effect'] == 'write' and keyless['owner'] is None and custom_tools.refs_of(keyless) == ()
    assert custom_tools.refs_of(_declaration(secret_refs=['b_key', 'a_key', 'b_key'])) == ('a_key', 'b_key')


@pytest.mark.parametrize('forge', ['read-with-refs', 'write-without-egress', 'unsorted-refs', 'ownerless-refs', 'code-value'])
def test_a_forged_write_module_never_loads(tmp_path, forge):
    """Compose re-checks the generated module: the declaration's grammar is closed, its name is its hash."""
    declaration = _declaration()
    forged = {'read-with-refs': {**declaration, 'effect': 'read'}, 'write-without-egress': {**declaration, 'egress': []},
              'unsorted-refs': {**declaration, 'secret_refs': ['b_key', 'a_key']},
              'ownerless-refs': {**declaration, 'owner': None},
              'code-value': {**declaration, 'secret_refs': ['sk-live-0123456789abcdef0123456789abcdef']}}[forge]
    module = _write(tmp_path, forged)
    bindings, problems = gather_bindings([module], _client_root=tmp_path)
    assert bindings == [] and problems == [f'{module} does not import (ValueError)'], forge
    assert check_module_sources(tmp_path, [module]) is False


def test_the_module_names_the_ref_and_never_a_value():
    declaration = _declaration()
    source = custom_tools.source_of(declaration)
    assert 'shop_key' in source and 'sk-' not in source and custom_tools.read_declaration(
        custom_tools.module_name(declaration), source) == declaration
    # and the same files by another person are another module (the owner is part of the declaration)
    other = custom_tools.declaration_of(MANIFEST, CODE, HASH, {**OWNER, 'subject_id': 'u2'})
    assert custom_tools.module_name(other) != custom_tools.module_name(declaration)


def test_the_engine_registers_a_declared_write_under_the_designers_identity_or_says_why_not(tmp_path):
    """The registration (hosts/scaffold_execution._register) reads the owner from the tested snapshot, so it names the same
    module the brain was told up front (`module_for`); an undeclared write is a recorded reason, not a module."""
    from agentogami.hosts.custom_tools import module_for
    from agentogami.hosts.scaffold_execution import ScaffoldExecution
    from agentogami.hosts.scaffold_registration import reviewed_hash

    def snapshot(manifest, code):
        return {'owner': OWNER, 'files': {'manifest.json': {'content': json.dumps(manifest)}, 'tool.py': {'content': code},
                                           'test_tool.py': {'content': 'def test_a(): pass\n'}}}
    execution = ScaffoldExecution(None, client_root=tmp_path)
    registered = execution._register(snapshot(MANIFEST, CODE))
    assert registered == {'module': module_for(MANIFEST, CODE, reviewed_hash(snapshot(MANIFEST, CODE)), owner=OWNER)}
    assert (tmp_path / 'src' / registered['module'] / '__init__.py').is_file()
    undeclared = execution._register(snapshot({**MANIFEST, 'side_effects': False, 'secret_refs': []}, CODE))
    assert 'declare it' in undeclared['not_a_tool'] and 'module' not in undeclared
    assert not (tmp_path / 'src' / undeclared.get('module', 'none')).exists()
    # with no owner (a host that cannot say whose keys) a keyed write is not registered
    assert 'which person' in ScaffoldExecution(None, client_root=tmp_path)._register(
        {**snapshot(MANIFEST, CODE), 'owner': None})['not_a_tool']


def test_the_sandbox_gives_a_tests_a_made_up_key_and_the_manifest_may_name_credentials_only_for_a_write():
    from agentogami.hosts import scaffold_execution
    # The tool's globals also define File (a str), the annotation of a file input
    assert "init_globals={'secret': secret, 'File': File, 'Reply': Reply}" in scaffold_execution._DRIVER
    assert "return 'sandbox-test-key'" in scaffold_execution._DRIVER


TESTS = ('# idempotent: one order per call; the key is the sku\n'
         'def test_happy(): assert create_order is not None\n'
         'def test_rejects_bad_input(): assert create_order is not None\n')


@pytest.mark.parametrize('manifest,refused', [
    (MANIFEST, False),
    ({**MANIFEST, 'side_effects': False}, True),                  # a tool that only reads gets no credential
    ({**MANIFEST, 'secret_refs': ['ws_0123456789ab/shop-key']}, True),   # a vault reference is not a credential name
])
def test_the_scaffold_capture_lets_a_declared_write_name_credentials_and_keeps_the_boundary_for_the_rest(
        tmp_path, manifest, refused):
    from brain.ext.scaffold import scaffold_tool
    from brain.ext.workspace import WorkspaceStore
    from agentogami.contracts import GuardViolation, Principal, PrincipalKind
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.scaffold_execution import capture
    principal = Principal(client_id='c', tenant_id='t', subject_id='owner', kind=PrincipalKind.USER,
                          scopes=frozenset({'tools.execute'}))
    products = ProductServices(tmp_path, workspaces=WorkspaceStore(tmp_path))
    wid = products.create(principal)
    scaffold_tool(products.owned(principal, wid), wid, 'create_order', CODE, TESTS, manifest)
    if refused:
        with pytest.raises(GuardViolation, match='credential boundary'):
            capture(products, principal, wid, 'create_order', 1)
    else:
        snapshot = capture(products, principal, wid, 'create_order', 1)
        assert snapshot['owner'] == {'client_id': 'c', 'tenant_id': 't', 'subject_id': 'owner'}
        assert snapshot['egress_hosts'] == ['api.shop.example']


def test_propose_domain_tool_names_a_declared_writes_module_under_the_designers_identity_and_says_what_happens(tmp_path):
    """The brain is told, up front, the module its tested scaffold becomes (the same name the engine registers under), that
    every call asks the client, which credential cards to open for its refs, and that nothing reaches the client's system in
    the self-test. An undeclared write is told how to declare it."""
    from types import SimpleNamespace
    from brain.domain_tool_destination import BrainDomainToolDestination
    from brain.ext.scaffold import approval_hash
    from brain.ext.workspace import WorkspaceStore
    from agentogami.hosts.custom_tools import module_for
    store = WorkspaceStore(tmp_path / 'ws')
    wid = store.create('client')
    principal = SimpleNamespace(**OWNER)
    destination = BrainDomainToolDestination(
        SimpleNamespace(store=store, workspace_id=wid, _status=lambda wid: None, principal=principal), registrar=module_for)
    code, tests = CODE, TESTS

    def propose(manifest, code=code):
        args = {'name': 'create_order', 'code': code, 'tests': tests, 'manifest': json.dumps(manifest)}
        action = SimpleNamespace(prepared=SimpleNamespace(args=args, tool='propose_domain_tool', tool_version='1',
                                                          resource_key=destination.resource('create_order')))
        return json.loads(destination.execute(action).model_result)
    result = propose(MANIFEST)
    expected = module_for(MANIFEST, code, approval_hash(store, wid, 'create_order', 1), owner=OWNER)
    assert result['module'] == expected, 'the module the brain is told is the one the engine registers'
    text = result['next']
    assert 'asks the client to approve it in plain words' in text or 'first asks the client to approve it' in text
    assert 'shop_key' in text and 'record_connection_need' in text and 'stand-in' in text
    assert 'the brain' not in text and 'sk-' not in text
    refused = propose({**MANIFEST, 'side_effects': False, 'secret_refs': [], 'version': 2})
    assert 'module' not in refused and 'declare it' in refused['next']
