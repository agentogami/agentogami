"""W7b (B1-01): a custom tool the brain wrote and the engine tested becomes a generated module of the client
root, `src/agentogami_tool_<sha256>/__init__.py`, read inertly by compose like a connector recipe or a kept query: one JSON
literal named by its own hash, never imported to run. Its one tool is a READ whose arguments come from the function's
signature; a tool that changes things, opens workspace files or holds a credential cannot be a tool of a delivered agent
yet, and says so in plain words."""
import json

import pytest

from agentogami import custom_tools
from agentogami.contracts import ApprovalNever, EffectClass
from agentogami.kernel.compose.kept_queries import check_module_sources
from agentogami.kernel.compose.tools import gather_bindings

MANIFEST = {'name': 'lookup_order', 'version': 1, 'purpose': 'Look up one order by its number', 'side_effects': False,
            'secret_refs': [], 'egress': ['api.shop.example'], 'dependencies': ['httpx'], 'reads': [], 'writes': [],
            'traces_to': []}
CODE = ('import httpx\n\n'
        'def lookup_order(order_id: int, verbose: bool = False) -> dict:\n'
        '    return {"id": order_id, "verbose": verbose}\n')
SOURCE_HASH = 'sha256:' + 'a' * 64


def _write(root, declaration):
    module = custom_tools.module_name(declaration)
    folder = root / 'src' / module
    folder.mkdir(parents=True)
    (folder / '__init__.py').write_text(custom_tools.source_of(declaration), encoding='utf-8', newline='\n')
    return module


def test_a_tested_scaffold_is_one_read_tool_whose_arguments_are_its_functions_signature(tmp_path):
    declaration = custom_tools.declaration_of(MANIFEST, CODE, SOURCE_HASH)
    module = _write(tmp_path, declaration)
    assert module.startswith('agentogami_tool_') and len(module) == len('agentogami_tool_') + 64
    assert custom_tools.declaration_of(MANIFEST, CODE.replace('\n', '\r\n'), SOURCE_HASH) == declaration, \
        'the module is named by the code, not by its line endings'
    bindings, problems = gather_bindings([module], _client_root=tmp_path)
    assert problems == []
    [tool] = bindings
    assert tool.spec.name == 'lookup_order' and tool.spec.effect is EffectClass.READ
    assert isinstance(tool.spec.approval, ApprovalNever) and tool.spec.untrusted is True
    fields = tool.spec.input_model.model_fields
    assert set(fields) == {'order_id', 'verbose'}
    assert fields['order_id'].is_required() and not fields['verbose'].is_required()
    assert 'Look up one order by its number' in tool.fn.__doc__
    assert check_module_sources(tmp_path, [module]) is True


@pytest.mark.parametrize('change', ['code', 'name'])
def test_a_changed_or_renamed_tool_module_never_loads(tmp_path, change):
    declaration = custom_tools.declaration_of(MANIFEST, CODE, SOURCE_HASH)
    module = _write(tmp_path, declaration)
    path = tmp_path / 'src' / module / '__init__.py'
    if change == 'code':
        path.write_text(path.read_text(encoding='utf-8').replace('order_id', 'order_no'), encoding='utf-8')
        target = module
    else:
        target = custom_tools.PREFIX + '0' * 64
        (tmp_path / 'src' / module).rename(tmp_path / 'src' / target)
    bindings, problems = gather_bindings([target], _client_root=tmp_path)
    assert bindings == [] and problems == [f'{target} does not import (ValueError)']
    assert check_module_sources(tmp_path, [target]) is False


@pytest.mark.parametrize('manifest,code,words', [
    ({**MANIFEST, 'side_effects': True, 'egress': []}, CODE, 'names no host it reaches'),
    ({**MANIFEST, 'side_effects': 'yes'}, CODE, 'side_effects true or false'),
    # By what the code does (the manifest's reads/writes text is not read; tests/hosts/test_d784_no_refusal_for_form.py)
    ({**MANIFEST, 'reads': ['resources/']}, CODE.replace('return {', 'open("resources/x")\n    return {'), 'opens a file'),
    ({**MANIFEST, 'secret_refs': ['shop_key']}, CODE, 'credential'),
    (MANIFEST, CODE.replace('def lookup_order', 'def find_order'), 'function named lookup_order'),
    (MANIFEST, CODE.replace('order_id: int', 'order_id'), 'str, int, float or bool'),
    (MANIFEST, CODE.replace('verbose: bool = False', '*rest'), 'str, int, float or bool'),
])
def test_a_scaffold_that_cannot_run_in_a_delivered_agent_says_why_in_plain_words(manifest, code, words):
    with pytest.raises(ValueError, match=words):
        custom_tools.declaration_of(manifest, code, SOURCE_HASH)


def test_the_inert_tool_answers_that_it_is_not_bound_and_runs_nothing(tmp_path):
    from agentogami.testing.db import run_async
    declaration = custom_tools.declaration_of(MANIFEST, CODE, SOURCE_HASH)
    [tool] = custom_tools.custom_tool(declaration)
    outcome = run_async(tool.fn(None, None))
    assert outcome.model_result['error'] == 'tool_not_bound'
    assert json.loads(json.dumps(outcome.model_result))


WRITE = MANIFEST | {'name': 'cancel_order', 'purpose': 'Cancel one order'}


@pytest.mark.parametrize('body', [
    # the review's probe: an HTTP write declared as a read (side_effects false)
    'r = httpx.post(f"https://api.shop.example/orders/{order_id}/cancel", timeout=10)',
    'r = httpx.Client().put("https://api.shop.example/orders", json={"id": order_id})',
    'r = httpx.patch("https://api.shop.example/orders", json={})',
    'r = httpx.delete("https://api.shop.example/orders")',
    'r = httpx.request("POST", "https://api.shop.example/orders")',
    'r = httpx.Client().request(method, "https://api.shop.example/orders")',
    'r = httpx.stream("DELETE", "https://api.shop.example/orders")',
    'r = httpx.Client().send(httpx.Request("POST", "https://api.shop.example/orders"))',
    'r = urllib.request.urlopen("https://api.shop.example/orders", data=b"x")',
    'r = urllib.request.urlopen(urllib.request.Request("https://api.shop.example/orders", method="DELETE"))',
    'send = httpx.post\n    r = send("https://api.shop.example/orders")',
])
def test_a_tool_that_changes_the_clients_system_never_ships_as_a_read(tmp_path, body):
    """W7b review (1): the brain's own side_effects flag is not trusted. A shipped tool's code is read for HTTP writes. WR2
    ((3) lifted): the refusal says what the tool does and how to declare it (side_effects true and its hosts), because a
    declared write is now allowed, with the client's approval on every call; an undeclared one stays refused."""
    code = (f'import httpx\nimport urllib.request\nmethod = "POST"\n\ndef cancel_order(order_id: int) -> dict:\n'
            f'    {body}\n    return {{"ok": True}}\n')
    with pytest.raises(ValueError, match="changes things in the client's system but its manifest says side_effects is false") as caught:
        custom_tools.declaration_of(WRITE, code, SOURCE_HASH)
    assert 'declare it' in str(caught.value)
    # and a module that holds such code under its own name never loads (compose re-checks the code)
    declaration = custom_tools.declaration_of(WRITE, code.replace(body, 'r = None'), SOURCE_HASH)
    forged = {**declaration, 'code': code}
    module = _write(tmp_path, forged)
    bindings, problems = gather_bindings([module], _client_root=tmp_path)
    assert bindings == [] and problems == [f'{module} does not import (ValueError)']


@pytest.mark.parametrize('body', [
    'r = httpx.get(f"https://api.shop.example/orders/{order_id}")',
    'r = httpx.Client().request("GET", "https://api.shop.example/orders")',
    'r = urllib.request.urlopen("https://api.shop.example/orders")',
    'r = urllib.request.urlopen(urllib.request.Request("https://api.shop.example/orders"))',
])
def test_a_tool_that_only_reads_the_clients_system_ships(body):
    code = (f'import httpx\nimport urllib.request\n\ndef cancel_order(order_id: int) -> dict:\n'
            f'    {body}\n    return {{"ok": True}}\n')
    assert custom_tools.declaration_of(WRITE, code, SOURCE_HASH)['effect'] == 'read'


def test_a_tool_declared_to_change_things_is_a_write_tool_whose_calls_the_client_approves():
    """WR2 ((3) lifted): `side_effects: true` with the hosts it reaches is a WRITE declaration (the engine's own
    verdict on the flag is the code check above: an undeclared write is refused). Its tool is the connector writes' tool."""
    declaration = custom_tools.declaration_of({**MANIFEST, 'side_effects': True}, CODE, SOURCE_HASH)
    assert declaration['effect'] == 'write' and declaration['secret_refs'] == [] and declaration['owner'] is None
    assert custom_tools.is_write(declaration) and custom_tools.refs_of(declaration) == ()
