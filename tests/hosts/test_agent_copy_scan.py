"""Issue #111 / spec A1: the two-principal core is unreachable in fact, the route module calls only the public entries, the switch means what it says."""
import ast
from pathlib import Path

import pytest

from agentogami.hosts import agent_copy_routes
from test_api import api_db, no_network  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
CORE = '_copy_between_principals'


def _sources(*tops):
    for top in tops:
        yield from (ROOT / top).rglob('*.py')


def test_the_core_name_appears_only_in_its_module_and_the_isolation_test():
    found = sorted(str(path.relative_to(ROOT)) for path in _sources('agentogami', 'clients', 'tests')
                   if CORE in path.read_text(encoding='utf-8') and path.name != 'test_agent_copy_scan.py')
    assert found == ['agentogami/hosts/agent_copy.py', 'tests/hosts/test_agent_copy_isolation.py']


def test_the_route_module_references_only_the_public_entries():
    tree = ast.parse((ROOT / 'agentogami/hosts/agent_copy_routes.py').read_text(encoding='utf-8'))
    public = {'Ports', 'CopyRefused', 'check_owner', 'preview_own_agent', 'copy_own_agent', 'sweep', 'sweep_offers', 'preview_offer', 'send_offer', 'my_offers', 'view_offer',
              'accept_offer', 'decline_offer', 'revoke_offer', 'erase_copy', 'ERASE_REASON', 'close_offers_for_workspace'}
    used = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == 'agent_copy'}
    assert used and used <= public, used - public
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)} | {node.name for node in ast.walk(tree) if isinstance(node, ast.alias)}
    assert CORE not in names and not any(name.startswith('_') and name.endswith('principals') for name in names)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.endswith('agent_copy'):
            pytest.fail('agent_copy is imported as a module only, never by name')


def test_a_copys_click_never_auto_decides_a_card():
    """§6 `decide_for_self_test`: a copy's own job is refused first in `_stand_in_call`, before anything else it reads (a card therefore waits and the case grades from the
    pause), and that is the one check a self-test says yes through: a pending or decided card (`_self_test_eligible`) and a call that needs no card (`self_test_word`). What
    both answer for a copy is tested in test_http_recipe_writes.py (`copys-click`)."""
    tree = ast.parse((ROOT / 'agentogami/hosts/quality_starter.py').read_text(encoding='utf-8'))
    functions = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef)}
    first_test = next(node for node in functions['_stand_in_call'].body if isinstance(node, ast.If))
    assert ast.unparse(first_test) == 'if await self._copy_claim():\n    return False'
    answers = [ast.unparse(node.value) for node in ast.walk(functions['_self_test_eligible']) if isinstance(node, ast.Return)]
    assert sorted(answers) == ['False', 'await self._stand_in_call(operation, run)'], 'a card has no other way to a yes'
    yes = [ast.unparse(node.value) for node in ast.walk(functions['self_test_word']) if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == 'stands_in']
    assert sorted(yes) == ['False', 'not self.platform_case and await self._stand_in_call(call, run)'], 'nor has a call without a card'


def test_the_core_is_called_only_by_the_owner_copy_and_by_acceptance():
    """Phase 2: the two-principal core has exactly two callers. The owner's own copy passes `actor` as both principals; `accept_offer` passes the signed-in `actor` as the target
    (a parameter of the entry, never a body field) and the sender it read back from its own records."""
    tree = ast.parse((ROOT / 'agentogami/hosts/agent_copy.py').read_text(encoding='utf-8'))
    calls = []
    for function in ast.walk(tree):
        if not isinstance(function, (ast.AsyncFunctionDef, ast.FunctionDef)):
            continue
        for node in ast.walk(function):
            if isinstance(node, ast.Call) and getattr(node.func, 'id', None) == CORE:
                calls.append((function.name, {kw.arg: getattr(kw.value, 'id', None) for kw in node.keywords}))
    assert sorted(name for name, _ in calls) == ['accept_offer', 'copy_own_agent']
    keywords = dict(calls)
    assert keywords['copy_own_agent']['source'] == 'actor' and keywords['copy_own_agent']['target'] == 'actor'
    assert keywords['accept_offer']['target'] == 'actor' and keywords['accept_offer']['source'] == 'sender'


def test_the_real_retirement_composition_closes_offers():
    """Must-fix 4: the deployment's coordinator is built with the hook; only `workspace_deletion` wires it, through the route module."""
    source = (ROOT / 'agentogami/hosts/workspace_deletion.py').read_text(encoding='utf-8')
    assert 'on_decided=(close_offers_for_workspace,)' in source


def test_the_erase_entry_has_exactly_one_caller():
    """§4: the coordinator's entry without the human-owner check is reached only through `erase_copy`, which proves the audit row first."""
    callers = sorted(str(path.relative_to(ROOT)) for path in _sources('agentogami', 'clients')
                     if '.erase_copied_workspace(' in path.read_text(encoding='utf-8'))
    assert callers == ['agentogami/hosts/agent_copy.py']


def test_only_the_route_module_imports_agent_copy_and_import_copied_has_one_caller():
    importers = sorted(str(path.relative_to(ROOT)) for path in _sources('agentogami', 'clients')
        if any(isinstance(node, ast.ImportFrom) and (node.module == 'agentogami.hosts.agent_copy'
                                                      or (node.module == 'agentogami.hosts' and any(alias.name == 'agent_copy' for alias in node.names)))
               or (isinstance(node, ast.Import) and any(alias.name == 'agentogami.hosts.agent_copy' for alias in node.names))
               for node in ast.walk(ast.parse(path.read_text(encoding='utf-8')))))
    assert importers == ['agentogami/hosts/agent_copy_routes.py']
    callers = sorted(str(path.relative_to(ROOT)) for path in _sources('agentogami', 'clients')
                     if '.import_copied(' in path.read_text(encoding='utf-8'))
    assert callers == ['agentogami/hosts/agent_copy.py']


def test_agent_copies_is_written_by_exactly_one_module_and_the_core_uses_no_system_scope():
    for path in _sources('agentogami', 'clients'):
        text = path.read_text(encoding='utf-8')
        if path.name == 'agent_copy.py':
            assert not [node for node in ast.walk(ast.parse(text)) if isinstance(node, ast.Attribute) and node.attr == 'system' and getattr(node.value, 'id', '') == 'Scope'], 'no Scope.system'
            continue
        tree = ast.parse(text)
        if 'agent_copies' not in text:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, 'attr', None) in ('update', 'insert', 'delete') and node.args and 'agent_copies' in ast.dump(node.args[0]):
                pytest.fail(f'{path} writes agent_copies')


@pytest.mark.parametrize('value, expected', [(None, False), ('', False), ('0', False), ('true', False), ('yes', False), ('1', True)])
def test_the_switch_is_on_only_for_exactly_one(value, expected):
    environ = {} if value is None else {agent_copy_routes.SWITCH: value}
    assert agent_copy_routes.copy_enabled(environ) is expected


def test_the_body_never_names_a_principal():
    """Phase 2 adds `email` to the same body (§2); it never gains a tenant, a subject or any other person's id."""
    from pydantic import ValidationError
    fine = {'request_key': 'k', 'spec_hash': 's', 'sources_digest': 'd', 'travel_digest': 't', 'consent_sha256': '0' * 64, 'language': 'en'}
    agent_copy_routes.CopyBody(**fine, email='a@example.com', rights_confirmed=True)
    for forbidden in ('tenant_id', 'subject_id', 'target', 'recipient', 'principal', 'copy_id'):
        with pytest.raises(ValidationError):
            agent_copy_routes.CopyBody(**fine, **{forbidden: 'x'})
    for forbidden in ('recipient', 'tenant_id', 'subject_id', 'offer_id'):
        with pytest.raises(ValidationError):
            agent_copy_routes.AcceptBody(consent_sha256='0' * 64, **{forbidden: 'x'})


def _paths(routes):
    for route in routes:
        if hasattr(route, 'original_router'):
            yield from _paths(route.original_router.routes)
        elif hasattr(route, 'path'):
            yield route.path


@pytest.mark.postgres
@pytest.mark.parametrize('switch, expect_status', [(None, 404), ('0', 404), ('1', 200)])
def test_copy_routes_absent_when_switch_off(api_db, tmp_path, monkeypatch, switch, expect_status):
    """The real application: unset or anything but `1` the routes are not mounted (the plain 404 of an absent route); `1` answers a Preview that refuses by name."""
    from test_api import ALICE, on_the_host
    from test_client_export_designed_knowledge import rig
    if switch is None:
        monkeypatch.delenv('AGENTOGAMI_AGENT_COPY', raising=False)
    else:
        monkeypatch.setenv('AGENTOGAMI_AGENT_COPY', switch)
    root, actor, products, serve = rig(api_db, tmp_path)
    wid = products.create(actor)

    async def scenario():
        async with serve({}) as (api, kernel, products):
            preview = await api.post(f'/api/workspaces/{wid}/copies/preview', headers=ALICE, json={'language': 'en'})
            assert preview.status_code == expect_status, preview.text
            if expect_status == 200:
                assert preview.json()['ok'] is False and 'not_committed_build' in preview.json()['refusals']
                refused = await api.post(f'/api/workspaces/{wid}/copies', headers=ALICE, json={'request_key': 'k', 'spec_hash': 's', 'sources_digest': 'd',
                    'travel_digest': 't', 'consent_sha256': '0' * 64, 'tenant_id': 'someone-else'})
                assert refused.status_code == 422, 'a body cannot name a principal: ProductBody forbids extra fields'
                sent = await api.post(f'/api/workspaces/{wid}/copies', headers=ALICE, json={'request_key': 'k', 'spec_hash': 's', 'sources_digest': 'd',
                    'travel_digest': 't', 'consent_sha256': '0' * 64, 'email': 'someone@example.com'})
                assert sent.status_code == 409 and sent.json()['code'] == 'rights_not_confirmed' and 'someone@example.com' not in sent.text
            start = await api.post(f'/api/workspaces/{wid}/copies', headers=ALICE, json={'request_key': 'k', 'spec_hash': 's', 'sources_digest': 'd',
                'travel_digest': 't', 'consent_sha256': '0' * 64})
            assert start.status_code == (404 if switch != '1' else 409)
            copies = await api.get('/api/admin/agent-copies', headers=ALICE)
            assert copies.status_code == 404, 'the audit list is for the deployment operator only'
            offers = await api.get('/api/copy-offers', headers=ALICE)
            assert offers.status_code == expect_status
            if expect_status == 200:
                assert offers.json() == {'received': [], 'sent': []}
            unknown = await api.get('/api/copy-offers/no-such-offer', headers=ALICE)
            assert unknown.status_code == 404
            forged = await api.post('/api/copy-offers/no-such-offer/accept', headers=ALICE, json={'consent_sha256': '0' * 64, 'language': 'en'})
            assert forged.status_code == 404, forged.text
            revoke = await api.post('/api/copy-offers/no-such-offer/revoke', headers=ALICE)
            assert revoke.status_code == 404
            erase_as_person = await api.post('/api/admin/agent-copies/no-such-copy/erase', headers=ALICE, json={'reason': 'legal_order'})
            assert erase_as_person.status_code == 404, 'operator only'
            assert any(path.endswith('/agent-copies/{copy_id}/erase') for path in _paths(api._transport.app.routes)), 'mounted whatever the switch says: a legal order does not depend on a feature switch'
    on_the_host(root, scenario())
